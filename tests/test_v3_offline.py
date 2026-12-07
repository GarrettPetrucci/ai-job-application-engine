"""Exercise the real V3 dashboard, queue, and local Chrome handoff."""
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from unittest import TestCase, main, skipUnless
import json
import os
import socket

from openpyxl import load_workbook
from playwright.sync_api import sync_playwright

from aje_v3.email_confirmation import GmailConfirmationMailbox, check_confirmations
from aje_v3.offline import OfflineNetwork, playwright_startup
from aje_v3.runtime import Demo


def wait_for(check, label, *, timeout=40):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if value := check():
            return value
        sleep(.25)
    raise AssertionError(f"Timed out waiting for {label}")


def exercise_dashboard(screenshots=None):
    test = TestCase()
    guard = OfflineNetwork()
    with Demo(headless=True, network=guard) as demo:
        work, owner, db = demo.workflow, demo.owner, demo.engine.db
        errors = []
        with test.assertRaises(PermissionError):
            socket.getaddrinfo("outside.example.test", 443)
        with test.assertRaises(PermissionError):
            socket.create_connection(("192.0.2.1", 443), timeout=.2)
        with test.assertRaises(PermissionError):
            socket.create_connection(("127.0.0.1", 11434), timeout=.2)
        with playwright_startup():
            driver = sync_playwright().start()
        chrome = driver.chromium.launch(channel="chrome", headless=True,
                                       args=["--disable-background-networking", "--no-proxy-server",
                                             "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"])
        try:
            context = chrome.new_context(viewport={"width": 1440, "height": 1090}, device_scale_factor=1)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(demo.dashboard.launch_url)
            page.locator("#main-work").click()

            def application(company):
                return next((row for row in work.rows() if row["company"] == company), {})

            def fully_prepared():
                return (application("Alder Metric Works").get("display_status") == "Fully Filled"
                        and application("Juniper Signal Lab").get("display_status") == "Partially Filled"
                        and application("Copper Current Studio").get("display_status") == "Documents Ready"
                        and not work.enabled and not work.work_task and work.browser_operation != "prepare")

            wait_for(fully_prepared, "complete, partial, and unavailable fixtures")
            page.locator("#count-fully").get_by_text("1").wait_for() if False else None
            page.wait_for_function("document.querySelector('#count-fully').textContent.trim() === '1'")
            if screenshots:
                page.screenshot(path=str(screenshots / "v3-home.png"), animations="disabled")
            batch = db.latest_discovery_batch(owner)
            observations = {job["company"]: job for row in db.discovery_rows(batch["id"], owner)
                            if (job := json.loads(row["payload_json"]))}
            test.assertEqual(len(observations), 7)
            test.assertEqual(observations["Mica Transit Systems"]["provenance"]["official_verification"],
                             "Multiple possible matches")
            test.assertEqual(observations["Birch Ledger Works"]["provenance"]["official_verification"], "Rate limited")
            test.assertEqual(observations["Alder Metric Works"]["description_quality"], "full")
            test.assertEqual(observations["Sable Ridge Research"]["description_quality"], "snippet")
            test.assertTrue(db.alert_processed(owner, "fixture-alert-1"))
            test.assertTrue(db.alert_processed(owner, "fixture-alert-2"))
            test.assertFalse(db.alert_processed(owner, "fixture-alert-malformed"))
            test.assertFalse(application("Opal Measure Lab").get("session_available"))

            page.locator("#nav-search-results").click()
            page.locator("#search-rows").get_by_text("Alder Metric Works", exact=True).wait_for()
            if screenshots:
                page.screenshot(path=str(screenshots / "v3-search-results.png"), animations="disabled")
            test.assertEqual(page.locator('a[href^="https:"]').count(), 0)
            page.locator("#nav-applications").click()
            partial = application("Juniper Signal Lab")
            first = application("Alder Metric Works")
            first_sid, partial_sid = first["session_id"], partial["session_id"]
            test.assertNotEqual(first_sid, partial_sid)
            test.assertEqual(len(db.retained_employer_sessions(owner)), 2)
            with test.assertRaisesRegex(ValueError, "Preserve the existing"):
                work.request_shutdown()
            with db.connect() as sql:
                test.assertEqual(sql.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                test.assertEqual(sql.execute("PRAGMA foreign_key_check").fetchall(), [])
                overlapping = sql.execute(
                    """SELECT count(*) FROM runs a JOIN runs b ON a.id < b.id AND
                       a.started_at < b.finished_at AND b.started_at < a.finished_at"""
                ).fetchone()[0]
                test.assertGreater(overlapping, 0)
            details = json.loads(db.employer_session(partial_sid, owner)["details_json"])
            test.assertEqual({item["kind"] for item in details["attachments"]}, {"resume", "cover_letter"})
            paths = demo.engine.document_paths(partial["application_id"], owner, readable=False)
            for item in details["attachments"]:
                test.assertEqual(item["sha256"], sha256(paths[item["kind"]].read_bytes()).hexdigest())
                test.assertFalse(item["receipt"]["remote_accepted"])
            test.assertTrue(any("No approved answer" in question for question in partial["missing"]))
            run = db.run(db.application(partial["application_id"], owner)["latest_run_id"], owner)
            correction = json.loads(run["configuration_json"])["automatic_correction"]
            test.assertEqual(correction["initial_report"]["outcome"], "HARD_FAIL")
            test.assertNotEqual(json.loads(run["validation_json"])["outcome"], "HARD_FAIL")
            page.locator("#application-rows").get_by_role("button", name="Juniper Signal Lab").click()
            page.locator("#application-detail").get_by_text("Attached in form", exact=True).first.wait_for()
            page.get_by_text("Review checklist", exact=True).click()
            if screenshots:
                page.screenshot(path=str(screenshots / "v3-ready-for-review.png"), animations="disabled")
            page.reload()
            page.locator("#application-rows").get_by_role("button", name="Alder Metric Works").click()
            page.locator("#application-detail").get_by_role("button", name="Continue Prepared Application").click()

            def browser(sid):
                return work.engine._retained_employers[sid].browser

            def release_observed():
                return application("Alder Metric Works").get("handoff_released")

            wait_for(release_observed, "same-session handoff")
            def human_action():
                current = browser(first_sid)
                test.assertTrue(current.url.endswith("/forms/640101"))
                test.assertEqual(current.page.locator('input[name="email"]').input_value(), "candidate@example.test")
                test.assertEqual(current.page.locator('input[type="file"]').evaluate("(field) => field.files.length"), 1)
                if screenshots:
                    current.page.set_viewport_size({"width": 1440, "height": 900})
                    current.page.screenshot(path=str(screenshots / "v3-local-human-handoff.png"), animations="disabled")
                current.page.locator("#complete-fixture").click()
            work.browser.submit(human_action).result(timeout=15)
            wait_for(lambda: application("Alder Metric Works").get("display_status") == "Applied", "receipt reconciliation")
            test.assertEqual(db.submission_attempt(first["application_id"], owner)["state"], "CONFIRMED")
            test.assertEqual(check_confirmations(demo.engine, owner, GmailConfirmationMailbox(demo.mailbox))["confirmed"], 0)
            with db.connect() as sql:
                test.assertEqual(sql.execute("SELECT COUNT(*) FROM confirmed_submissions").fetchone()[0], 1)
            workbook = demo.engine.workspace.path("exports", owner + ".xlsx")
            wait_for(workbook.is_file, "Excel projection")
            book = load_workbook(workbook, read_only=True)
            try:
                data = list(book["Applications"].values)
                test.assertEqual(len(data), 2)
                test.assertEqual(data[1][0], first["application_id"])
                test.assertEqual(data[1][2], "Alder Metric Works")
            finally:
                book.close()
            page.locator("#nav-history").click()
            page.locator("#application-rows").get_by_role("button", name="Alder Metric Works").click()
            if screenshots:
                page.locator("#application-detail").get_by_role("heading", name="Data Engineer").wait_for()
                page.screenshot(path=str(screenshots / "v3-history-applied.png"), animations="disabled")

            page.locator("#nav-home").click()
            page.locator(".fixture-scenarios summary").click()
            page.get_by_role("button", name="Add ambiguous receipt").click()
            wait_for(lambda: db.has_email_confirmation_hold(partial["application_id"], owner), "ambiguous receipt review")
            test.assertIsNone(db.submission_attempt(partial["application_id"], owner))
            review = application("Juniper Signal Lab").get("display_status")
            test.assertEqual(review, "Confirmation pending")
            page.locator("#nav-applications").click()
            page.locator("#filter").select_option("Confirmation pending")
            page.locator("#application-rows").get_by_role("button", name="Juniper Signal Lab").click()
            page.get_by_text("Review email match", exact=True).click()
            if screenshots:
                page.screenshot(path=str(screenshots / "v3-needs-attention.png"), animations="disabled")
            page.get_by_role("button", name="Dismiss email match").click()
            wait_for(lambda: not db.has_email_confirmation_hold(partial["application_id"], owner),
                     "ambiguous receipt dismissal")
            page.locator("#filter").select_option("All")
            page.locator("#application-rows").get_by_role("button", name="Juniper Signal Lab").click()
            page.locator("#application-detail").get_by_role("button", name="Continue Prepared Application").click()
            wait_for(lambda: application("Juniper Signal Lab").get("handoff_released"), "partial-form handoff")
            def complete_partial():
                current = browser(partial_sid)
                current.page.locator("textarea").fill("A fictional validation example for the local demo.")
                current.page.locator("#complete-fixture").click()
            work.browser.submit(complete_partial).result(timeout=15)
            wait_for(lambda: application("Juniper Signal Lab").get("display_status") == "Applied", "parent-company receipt")
            attempt = db.submission_attempt(partial["application_id"], owner)
            test.assertIn("Verified recruiting organization matched", json.loads(attempt["receipt_json"])["matched_evidence"])
            test.assertEqual(check_confirmations(demo.engine, owner, GmailConfirmationMailbox(demo.mailbox))["confirmed"], 0)

            page.locator("#nav-home").click()
            sable = application("Sable Ridge Research")
            app_id = sable["application_id"]
            previous = db.application(app_id, owner)["latest_run_id"]
            page.get_by_role("button", name="Load revised posting").click()
            wait_for(lambda: demo.engine.tailoring_upgrade(owner, app_id), "version upgrade eligibility")
            prior_artifacts = demo.engine.document_paths(app_id, owner, readable=False)
            prior_bytes = {kind: path.read_bytes() for kind,path in prior_artifacts.items()}
            demo.writer.fail_for.add("Sable Ridge Research")
            with test.assertRaises(ValueError):
                demo.engine.improve_tailoring(owner, app_id, previous)
            test.assertEqual(db.application(app_id, owner)["latest_run_id"], previous)
            test.assertEqual({kind: path.read_bytes() for kind,path in prior_artifacts.items()}, prior_bytes)
            demo.writer.fail_for.remove("Sable Ridge Research")
            test.assertTrue(demo.engine.improve_tailoring(owner, app_id, previous))
            latest = db.application(app_id, owner)["latest_run_id"]
            test.assertNotEqual(latest, previous)
            run = db.run(latest, owner)
            test.assertEqual(json.loads(run["configuration_json"])["preparation_context"]["tailoring"], "full-posting")

            def attempt_external_navigation():
                # A separately prepared fixture browser keeps the primary
                # application and local receipt state out of the network test.
                candidate = work.browser_factory()
                candidate.runtime_factory = work._shared_browser_runtime
                candidate.open(demo.forms.origin + "/forms/640103")
                try:
                    with test.assertRaises(Exception):
                        candidate.page.goto("https://outside.example.test/", timeout=3000)
                    test.assertEqual(candidate.blocking_requests, 1)
                finally:
                    candidate.close()
            work.browser.submit(attempt_external_navigation).result(timeout=15)
            work.browser.submit(lambda: browser(partial_sid).page.close()).result(timeout=10)
            wait_for(lambda: db.employer_session(partial_sid, owner)["state"] == "CLOSED", "closed browser recovery")
            test.assertTrue(demo.engine.document_paths(partial["application_id"], owner, readable=False))
            page.locator("#nav-settings").click()
            page.locator("#gmail-state").get_by_text("Synthetic fixture mailbox").wait_for()
            if screenshots:
                page.screenshot(path=str(screenshots / "v3-settings.png"), animations="disabled")
            test.assertEqual(errors, [])
        finally:
            chrome.close()
            driver.stop()
    test.assertFalse(demo.root.exists())


class DashboardIntegrationTests(TestCase):
    @skipUnless(os.getenv("AJE_CHROME_TESTS") == "1", "set AJE_CHROME_TESTS=1 to run installed Chrome")
    def test_dashboard_workflow_and_loopback_boundaries(self):
        exercise_dashboard()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path)
    args, remaining = parser.parse_known_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
        exercise_dashboard(args.screenshots)
    else:
        main(argv=[__file__, *remaining])
