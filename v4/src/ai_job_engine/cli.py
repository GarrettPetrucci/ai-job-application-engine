"""Small command-line interface for setup, preparation, recovery and review."""
import argparse
import json
from pathlib import Path
import sys

from . import config
from .config import Workspace, example_search
from .documents import export_excel
from .evidence import import_bank
from .models import DiscoveredJob, JobInput, Profile, SearchPreferences, SubmissionStatus
from .workflow import Engine


# Setup, writing and approval steps of the former Python preparation workflow.
LEGACY_COMMANDS = {'prepare', 'prepare-job', 'approve', 'recover', 'chatgpt', 'ollama-probe'}


def parser():
    result = argparse.ArgumentParser(description="Discover real jobs, evaluate approved experience and populate the processing queue. No employer submissions.")
    result.add_argument("--home", type=Path, default=Path.cwd() / ".local", help="Runtime parent; dev and prod roots are always separate")
    result.add_argument("--env", choices=("dev", "prod"), default="dev")
    result.add_argument("--project-root", type=Path, help="Project directory for DEV application copies")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    command = commands.add_parser('dashboard', help='Open the local Job Engine dashboard in Chrome')
    command.add_argument('--port', type=int, default=8765)
    command.add_argument('--no-open', action='store_true', help='Print a one-use launch address without opening Chrome')
    command.add_argument('--no-employer-uploads', action='store_true', help='Suppress employer document uploads for this dashboard process')
    command.add_argument('--applicant', help='Applicant ID when the workspace contains more than one profile')
    command = commands.add_parser("record-manual-submission", help="Record a past application only after explicit user confirmation; never submits")
    command.add_argument("--applicant", required=True)
    command.add_argument("--application", required=True)
    command.add_argument("--submitted-at", required=True, help="ISO timestamp with timezone")
    command.add_argument("--destination", required=True)
    command.add_argument("--confirmed-by", required=True)
    command.add_argument("--evidence", required=True)
    command.add_argument("--reference", default="")
    command.add_argument("--notes", default="")
    command.add_argument("--confirm-submitted", action="store_true", required=True)
    command = commands.add_parser("record-receipt", help="Record a confirmation you saw for any employer; never submits")
    command.add_argument("--applicant")
    target = command.add_mutually_exclusive_group(required=True)
    target.add_argument("--application")
    target.add_argument("--job")
    command.add_argument("--kind", choices=["confirmation_page", "email_seen"], required=True)
    command.add_argument("--submitted-at", required=True, help="ISO timestamp with timezone")
    command.add_argument("--observed-at", help="When the page or email was seen; defaults to now")
    command.add_argument("--destination", required=True)
    command.add_argument("--evidence", required=True, help="What the page or email said")
    command.add_argument("--screenshot", type=Path)
    command.add_argument("--other-address", action="store_true", help="The success page is on a different site from the saved posting")
    command.add_argument("--submitted-again", choices=["yes", "no"], help="Required when an earlier attempt is uncertain")
    mode = command.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", action="store_true", help="Show what would be written and write nothing")
    mode.add_argument("--confirm-user-reviewed", action="store_true")
    command = commands.add_parser("add-application", help="Create the record for a job handled outside the engine; no documents")
    command.add_argument("--applicant")
    command.add_argument("--company", required=True)
    command.add_argument("--title", required=True)
    command.add_argument("--url", required=True)
    command.add_argument("--description", default="")
    command.add_argument("--different-posting", action="store_true")
    command = commands.add_parser("report-submission", help="Note that you submitted when there is no receipt yet")
    command.add_argument("--applicant")
    command.add_argument("--application", required=True)
    command.add_argument("--submitted-at", help="ISO timestamp with timezone")
    command.add_argument("--destination")
    command.add_argument("--confirm-user-reviewed", action="store_true", required=True)
    command = commands.add_parser("applied-rows", help="List confirmed applications as JSON; read only")
    command.add_argument("--applicant")
    command.add_argument("--since", help="ISO timestamp with timezone; rows changed since then")
    command = commands.add_parser("pipeline-session", help="Start or end a board session")
    command.add_argument("action", choices=["start", "end"])
    command.add_argument("--applicant")
    command.add_argument("--label", default="")
    command.add_argument("--session")
    command = commands.add_parser("pipeline-record", help="Record one step on the board; never submits")
    command.add_argument("--applicant")
    target = command.add_mutually_exclusive_group(required=True)
    target.add_argument("--job")
    target.add_argument("--url")
    command.add_argument("--stage", choices=["verify", "fit", "documents", "autofill", "review"], required=True)
    command.add_argument("--outcome", choices=["started", "passed", "closed", "skipped", "blocked", "uncertain", "reopened"], required=True)
    command.add_argument("--reason", default="")
    command.add_argument("--actor", choices=["claude", "user"], default="claude")
    command.add_argument("--session")
    command.add_argument("--evidence", type=Path, help="JSON file")
    command.add_argument("--occurred-at")
    command = commands.add_parser("pipeline-check-duplicate", help="Run duplicate protection for a pod and record the result")
    command.add_argument("--applicant")
    command.add_argument("--job", required=True)
    command.add_argument("--session")
    command = commands.add_parser("save-documents", help="Copy submitted documents, posting link and receipt into company folders")
    command.add_argument("--applicant")
    command = commands.add_parser("review-list", help="Show parked applications and saved answers as JSON; read only")
    command.add_argument("--applicant")
    command = commands.add_parser("review-claim", help="Take one ready application for a worker")
    command.add_argument("--applicant")
    command.add_argument("--worker", required=True)
    command.add_argument("--job", default="")
    command = commands.add_parser("review-done", help="Release a claimed application; never submits")
    command.add_argument("--applicant")
    command.add_argument("--worker", required=True)
    command.add_argument("--job", required=True)
    command.add_argument("--form", choices=["open", "partial", "none", "blocked"], required=True)
    command.add_argument("--tab", default="")
    command.add_argument("--tab-id", default="")
    command.add_argument("--note", default="")
    command = commands.add_parser("review-wait", help="Wait until an answered application can be resumed")
    command.add_argument("--applicant")
    command.add_argument("--minutes", type=float, default=600)
    command = commands.add_parser("review-dispatch", help="Claim and list what to hand to each specialist now; starts nothing")
    command.add_argument("--applicant")
    command = commands.add_parser("review-checked", help="Record the Quality Reviewer's verdict on a filled form")
    command.add_argument("--applicant")
    command.add_argument("--job", required=True)
    command.add_argument("--result", choices=["pass", "fail"], required=True)
    command.add_argument("--note", default="")
    command = commands.add_parser("review-receipts", help="Check Gmail now for employer receipts; read-only mail, never submits")
    command.add_argument("--applicant")
    command = commands.add_parser("review-renew", help="Keep a claim alive while its worker is still running")
    command.add_argument("--applicant")
    command.add_argument("--worker", required=True)
    command.add_argument("--job", required=True)
    command = commands.add_parser("review-add", help="Save what a parked application is waiting on; never submits")
    command.add_argument("--applicant")
    command.add_argument("--file", type=Path, required=True, help="JSON file")
    command = commands.add_parser("pipeline-link", help="Show two saved copies of one posting as one pod")
    command.add_argument("--applicant")
    command.add_argument("--job", required=True)
    command.add_argument("--same-as", required=True)
    command.add_argument("--basis", choices=["verified_same_posting", "user_confirmed", "separated"], required=True)
    command.add_argument("--evidence", type=Path, help="JSON file")
    command = commands.add_parser("record-application-response", help="Save an explicitly reviewed employer outcome; no email automation")
    command.add_argument("--applicant", required=True)
    command.add_argument("--application", required=True)
    command.add_argument("--status", choices=[s.value for s in SubmissionStatus], required=True)
    command.add_argument("--response", required=True)
    command.add_argument("--evidence", required=True)
    command.add_argument("--confirmed-by", required=True)
    command.add_argument("--next-action", default="")
    command.add_argument("--confirm-reviewed", action="store_true", required=True)
    command.add_argument("--confirm-offer", action="store_true")
    command = commands.add_parser("chatgpt", help="Official OAuth plan connection; never uses an API key")
    command.add_argument("action", choices=["login", "status", "models", "select", "confirm-included", "probe", "logout"])
    command.add_argument("--account", help="Saved registration ID; omitted on first sign-in")
    command.add_argument("--model", help="Exact slug discovered for the signed-in account")
    command.add_argument("--authorize-plan", action="store_true", help="Explicitly request consent again for a saved registration")
    command.add_argument("--reasoning-effort", choices=["default", "low", "medium", "high", "xhigh", "max"], help="Explicit Responses effort; documented support checked for GPT-6.1-Sol")
    command.add_argument("--included-only-confirmed", action="store_true", help="User confirms credits are disabled for this app in ChatGPT usage settings")
    commands.add_parser("ollama-probe", help="One tiny local-only request; no ChatGPT or application data")
    command = commands.add_parser("import-profile")
    command.add_argument("--profile", type=Path, required=True)
    command.add_argument("--bank", type=Path, required=True)
    command.add_argument("--approved-by", required=True)
    command = commands.add_parser("demo")
    command.add_argument("--repeat", action="store_true", help="Explicitly create a new run for an existing demo application")
    commands.add_parser("profiles")
    command = commands.add_parser("configure-search")
    command.add_argument("--applicant", required=True)
    preferences = command.add_mutually_exclusive_group(required=True)
    preferences.add_argument("--preferences", type=Path)
    preferences.add_argument("--preset", choices=["example"])
    command = commands.add_parser("discover")
    command.add_argument("--applicant", required=True)
    command = commands.add_parser('resolve-linkedin', help='Retry saved LinkedIn leads without reading Gmail')
    command.add_argument('--applicant', required=True)
    command.add_argument('--lead', type=Path, action='append', default=[],
                         help='Optional JSON file with evidence for one exact LinkedIn listing')
    command = commands.add_parser("requalify")
    command.add_argument("--applicant", required=True)
    command = commands.add_parser("resume-search")
    command.add_argument("--applicant", required=True)
    command.add_argument("--batch", required=True)
    command = commands.add_parser("control-search")
    command.add_argument("--applicant", required=True)
    command.add_argument("--batch", required=True)
    command.add_argument("--action", choices=["pause", "resume", "stop"], required=True)
    for name in ("search-status", "jobs"):
        command = commands.add_parser(name)
        command.add_argument("--applicant", required=True)
        command.add_argument("--batch")
    command = commands.add_parser('recheck-posting', help='Recheck one saved or verified-linked Greenhouse or Lever posting using public metadata')
    command.add_argument('--applicant', required=True)
    command.add_argument('--batch', required=True)
    command.add_argument('--job', required=True)
    command = commands.add_parser('refresh-saved-qualifications', help='Reassess existing saved results without discovery or preparation')
    command.add_argument('--applicant', required=True)
    command = commands.add_parser("prepare-job")
    command.add_argument("--applicant", required=True)
    command.add_argument("--batch", required=True)
    command.add_argument("--job", required=True)
    command.add_argument("--review-only", action="store_true", help="Development-only supervised documents from a stored engineering job; does not select it or change eligibility")
    command = commands.add_parser("prepare")
    command.add_argument("--applicant", required=True)
    command.add_argument("--company", required=True)
    command.add_argument("--title", required=True)
    command.add_argument("--jd", type=Path, required=True)
    command.add_argument("--url", default="")
    command.add_argument("--retry", action="store_true")
    for name in ("history", "export"):
        command = commands.add_parser(name)
        command.add_argument("--applicant", required=True)
    command = commands.add_parser("approve")
    command.add_argument("--applicant", required=True)
    command.add_argument("--application", required=True)
    command.add_argument("--reviewed-by", required=True)
    command.add_argument("--confirm-reviewed", action="store_true", required=True,
                         help="Confirm you checked factual claims, warnings and Word layout")
    command = commands.add_parser("recover")
    command.add_argument("--applicant", required=True)
    command.add_argument("--application", required=True)
    command.add_argument("--confirm-stopped", action="store_true", required=True,
                         help="Confirm the original preparation process has stopped")
    return result


def demo(engine, repeat=False):
    from .providers import DemoWriter, DeterministicAnalyzer
    profile = Profile(id="8ddf80e2-445e-46db-b757-a14ca3cff444", name="Example Applicant",
                      email="applicant@example.test", location="Example City", roles=[{
                          "employer": "Example Analytics", "title": "Data Analyst", "dates": "2023 to Present", "location": "Remote"}])
    bank = """Example Applicant — Approved Synthetic Career Bank
## Example Analytics — SQL Reporting
### What I Built
- Built SQL reports for 20 business users using documented requirements and reusable queries.
### Technologies
- SQL
- Excel
### Ownership
- Built the reporting queries independently; source tables were maintained by another team.
## Example Analytics — Data Quality Checks
### What I Built
- Created SQL data quality checks for missing values, duplicate records and inconsistent identifiers.
### Impact
- Made recurring reporting checks repeatable and documented the validation process for other analysts.
### Technologies
- SQL
- Excel
"""
    # The source bank lives in a temporary directory; only its approved snapshot persists.
    import tempfile
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "bank.md"
        path.write_text(bank, encoding="utf-8")
        import_bank(engine.workspace, engine.db, profile, path, "Synthetic fixture approval")
    job = JobInput(company="Example Company", title="Reporting Analyst",
                   description="Build SQL reporting and data quality checks. Document reusable queries and work with business users. Excel experience is preferred.")
    result = engine.prepare(profile.id, job, retry=repeat, writer=DemoWriter(), analyzer=DeterministicAnalyzer(), progress=print)
    print("SYNTHETIC DEMO ONLY: no live model call and no employer submission")
    print(json.dumps(result, indent=2))
    for kind, path in engine.document_paths(result["id"], profile.id).items():
        print(kind + ": " + str(path))
    return result


def _sole_applicant(engine):
    with engine.db.connect() as conn:
        rows = [row[0] for row in conn.execute("SELECT id FROM applicants")]
    if len(rows) != 1:
        raise ValueError("Name the applicant with --applicant.")
    return rows[0]


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")
    args = parser().parse_args(argv)
    try:
        if args.command in LEGACY_COMMANDS and not config.LEGACY_PREPARATION:
            raise ValueError(config.LEGACY_PREPARATION_OFF)
        workspace = Workspace(args.home, args.env, project_root=args.project_root)
        if args.command == 'dashboard':
            from .dashboard_server import launch_dashboard
            launch_dashboard(workspace, port=args.port, open_browser=not args.no_open, applicant=args.applicant,
                             allow_attachments=not args.no_employer_uploads)
            return 0
        if args.command in {"chatgpt", "ollama-probe"}:
            if args.env != "dev":
                raise ValueError("Initial provider integration and probes are restricted to development.")
            if args.command == "ollama-probe":
                from .providers import OllamaWriter
                print(json.dumps(OllamaWriter(workspace.settings()).probe(), indent=2))
                return 0
            from .chatgpt import ChatGPTClient
            client = ChatGPTClient(workspace.path("chatgpt"))
            if args.action == "login":
                print("Continue with ChatGPT in the system browser. Awaiting explicit authorization.", flush=True)
                result = client.sign_in(account_id=args.account, authorize_plan=args.authorize_plan)
                for account in result["accounts"]:
                    account.pop("label", None)
            elif args.action == "status":
                result = client.status()
                for account in result["accounts"]:
                    account.pop("label", None)
            elif args.action == "models":
                if args.account:
                    client.select(args.account)
                result = client.models()
            elif args.action == "select":
                if args.account:
                    client.select(args.account)
                if not args.model or args.model not in {m["slug"] for m in client.models()}:
                    raise ValueError("Select an exact model slug from this ChatGPT account's current catalog.")
                updates = {"writer": "chatgpt", "chatgpt_model": args.model}
                if args.reasoning_effort:
                    updates["chatgpt_reasoning_effort"] = None if args.reasoning_effort == "default" else args.reasoning_effort
                settings = workspace.settings().model_copy(update=updates)
                workspace.save_settings(settings)
                result = {"writer": "chatgpt", "selected_model": args.model, "reasoning_effort": settings.chatgpt_reasoning_effort, "preparation_enabled": settings.preparation_enabled}
            elif args.action in {"confirm-included", "probe"}:
                if not args.included_only_confirmed:
                    raise ValueError("Confirm this app's credit use is OFF in ChatGPT usage settings, then use --included-only-confirmed. No purchase or credit-setting change is automated.")
                client.confirm_included_only()
                if args.action == "probe":
                    if not args.model:
                        raise ValueError("Choose a model slug from chatgpt models before probing.")
                    effort = workspace.settings().chatgpt_reasoning_effort if args.reasoning_effort is None else None if args.reasoning_effort == "default" else args.reasoning_effort
                    result = client.complete(args.model, [{"role": "user", "content": "Say exactly: Hello, world!"}], reasoning_effort=effort, timeout=60)
                else:
                    result = {"user_confirmed_no_credits": True, "server_funding_setting_independently_verified": False}
            else:
                result = client.sign_out()
            print(json.dumps(result, indent=2))
            return 0
        if args.command == 'recheck-posting':
            from .database import Database
            from .posting_recheck import recheck_posting

            db = Database(workspace.database, workspace.environment, read_only=True)
            print(json.dumps(recheck_posting(db, workspace, args.applicant, args.batch, args.job), indent=2))
            return 0
        if args.command == 'refresh-saved-qualifications':
            from .database import Database
            from .saved_qualification import refresh_saved_qualifications

            db = Database(workspace.database, workspace.environment)
            print(json.dumps(refresh_saved_qualifications(workspace, db, args.applicant), indent=2))
            return 0
        engine = Engine(workspace)
        if args.command == "save-documents":
            from . import saved_documents
            print(json.dumps(saved_documents.backfill(engine, args.applicant or _sole_applicant(engine)), indent=2))
        elif args.command in {"review-claim", "review-done", "review-wait", "review-dispatch", "review-checked", "review-renew", "review-receipts"}:
            from . import review_answers
            owner = args.applicant or _sole_applicant(engine)
            if args.command == "review-receipts":
                from .email_confirmation import GmailConfirmationMailbox, check_confirmations
                result = check_confirmations(engine, owner, GmailConfirmationMailbox(engine.gmail_client(owner)))
                result.pop("diagnostics", None)
            elif args.command == "review-dispatch":
                result = review_answers.dispatch(engine, owner)
            elif args.command == "review-renew":
                result = review_answers.renew(engine, owner, args.job, args.worker)
            elif args.command == "review-checked":
                result = review_answers.checked(engine, owner, args.job, args.result == "pass", args.note)
            elif args.command == "review-claim":
                result = review_answers.claim(engine, owner, args.worker, args.job)
            elif args.command == "review-done":
                result = review_answers.release(engine, owner, args.job, args.worker, args.form,
                                                tab=args.tab, tab_id=args.tab_id, note=args.note)
            else:
                result = review_answers.wait(engine, owner, args.minutes * 60)
            if args.command != "review-wait" and not review_answers._watching(engine):
                result["watcher"] = "NOT WATCHING: start review-wait in the background before ending the turn"
            print(json.dumps(result, indent=2))
        elif args.command in {"review-list", "review-add"}:
            from . import review_answers
            owner = args.applicant or _sole_applicant(engine)
            result = (review_answers.queue(engine, owner) if args.command == "review-list"
                      else review_answers.add(engine, owner, json.loads(args.file.read_text(encoding="utf-8-sig"))))
            print(json.dumps(result, indent=2))
        elif args.command.startswith("pipeline-"):
            from . import pipeline
            owner = args.applicant or _sole_applicant(engine)
            evidence = json.loads(args.evidence.read_text(encoding="utf-8-sig")) if getattr(args, "evidence", None) else None
            if args.command == "pipeline-session":
                if args.action == "start":
                    result = {"session_id": pipeline.start_session(engine, owner, args.label)}
                else:
                    pipeline.end_session(engine, owner, args.session)
                    result = {"result": "ended"}
            elif args.command == "pipeline-record":
                job = args.job or pipeline.find_job(engine, args.url)
                result = pipeline.record(engine, owner, job, args.stage, args.outcome, reason=args.reason, actor=args.actor,
                    session_id=args.session, evidence=evidence, occurred_at=args.occurred_at)
            elif args.command == "pipeline-check-duplicate":
                result = pipeline.check_duplicate(engine, owner, args.job, session_id=args.session)
            else:
                result = pipeline.link(engine, owner, args.job, args.same_as, args.basis, evidence)
            print(json.dumps(result, indent=2))
        elif args.command in {"record-receipt", "add-application", "report-submission", "applied-rows"}:
            from . import receipts
            owner = args.applicant or _sole_applicant(engine)
            if args.command == "record-receipt":
                result = receipts.record_receipt(engine, owner, application_id=args.application, job_id=args.job,
                    kind=args.kind, submitted_at=args.submitted_at, observed_at=args.observed_at,
                    destination=args.destination, evidence=args.evidence,
                    screenshot=args.screenshot.read_bytes() if args.screenshot else None,
                    submitted_again=None if args.submitted_again is None else args.submitted_again == "yes",
                    preview=args.preview, other_address=args.other_address)
                if not args.preview:
                    # The receipt is already saved; a copy problem must not look like a failed receipt.
                    from . import saved_documents
                    try:
                        with engine.db.connect() as conn:
                            job = conn.execute('SELECT job_id FROM applications WHERE id=?',
                                               (result['application_id'],)).fetchone()[0]
                        result['documents'] = saved_documents.save(engine, owner, job)
                    except (ValueError, OSError, KeyError) as error:
                        result['documents'] = {'error': str(error)}
            elif args.command == "add-application":
                result = receipts.add_application(engine, owner, company=args.company, title=args.title, url=args.url,
                    description=args.description, different_posting=args.different_posting)
            elif args.command == "report-submission":
                engine.db.report_manual_submission(args.application, owner, submitted_at=args.submitted_at,
                                                   destination=args.destination)
                result = {"result": "waiting for a receipt", "application_id": args.application}
            else:
                result = receipts.applied_rows(engine, owner, since=args.since)
            print(json.dumps(result, indent=2))
        elif args.command == "record-manual-submission":
            engine.db.record_manual_submission(args.application,args.applicant,submitted_at=args.submitted_at,
                destination=args.destination,confirmed_by=args.confirmed_by,evidence=args.evidence,
                reference=args.reference,notes=args.notes,confirmed=args.confirm_submitted)
            print("Confirmed historical manual submission recorded; no employer interaction performed.")
            print(export_excel(workspace,engine.db,args.applicant))
        elif args.command == "record-application-response":
            engine.db.record_application_response(args.application,args.applicant,status=args.status,response=args.response,
                evidence=args.evidence,confirmed_by=args.confirmed_by,next_action=args.next_action,
                confirmed=args.confirm_reviewed,confirmed_offer=args.confirm_offer)
            print("User-reviewed application outcome recorded: "+args.status)
            print(export_excel(workspace,engine.db,args.applicant))
        elif args.command == "init":
            print("Initialized " + str(engine.workspace.root))
        elif args.command == "import-profile":
            profile = Profile.model_validate_json(args.profile.read_text(encoding="utf-8-sig"))
            print(import_bank(engine.workspace, engine.db, profile, args.bank, args.approved_by))
        elif args.command == "profiles":
            for profile in engine.db.profiles():
                print(profile.id + "  " + profile.name)
        elif args.command == "configure-search":
            if args.preset:
                preferences = example_search()
            else:
                preferences = SearchPreferences.model_validate_json(args.preferences.read_text(encoding="utf-8-sig"))
            engine.set_search_preferences(args.applicant, preferences)
            print("Applicant-specific search preferences saved. Career Bank facts were not changed.")
        elif args.command == "requalify":
            batch_id = engine.reconcile_discovery(args.applicant)
            print(json.dumps({"batch": batch_id, "mode": "cached reconciliation; not live discovery",
                              **engine.db.discovery_summary(batch_id, args.applicant)}, indent=2))
        elif args.command in {"discover", "resume-search"}:
            batch_id = engine.start_discovery(args.applicant) if args.command == "discover" else args.batch
            print("Batch: " + batch_id + " — LIVE public-source discovery")
            print(json.dumps(engine.run_discovery(batch_id, args.applicant, progress=print), indent=2))
        elif args.command == 'resolve-linkedin':
            details = [json.loads(path.read_text(encoding='utf-8-sig')) for path in args.lead]
            batch_id = engine.start_discovery(args.applicant, retry_linkedin=True, linkedin_details=details)
            print(json.dumps({'batch': batch_id, **engine.run_discovery(batch_id, args.applicant)}, indent=2))
        elif args.command == "control-search":
            engine.control_discovery(args.batch, args.applicant, args.action)
            print("Search control request saved: " + args.action)
        elif args.command in {"jobs", "search-status"}:
            batch = (engine.db.discovery_batch(args.batch, args.applicant) if args.batch else
                     engine.db.latest_discovery_batch(args.applicant, since=engine.workspace.operational_since()))
            if not batch:
                raise ValueError("This applicant has no discovery batch.")
            if args.command == "search-status":
                print(json.dumps({"batch": batch["id"], "mode": batch["mode"], "status": batch["status"],
                    **engine.db.discovery_summary(batch["id"], args.applicant)}, indent=2))
            else:
                rows = []
                for row in engine.db.discovery_rows(batch["id"], args.applicant):
                    job = DiscoveredJob.model_validate_json(row["payload_json"])
                    qualification = (json.loads(row["qualification_json"] or "{}") if job.description_quality == 'full'
                                     else {'outcome': 'Not Yet Assessed'})
                    rows.append({"id": row["job_id"], "company": job.company, "title": job.title, "location": job.location,
                        "outcome": qualification.get("outcome"), "score": qualification.get("score"),
                        "selected": bool(row["selected"]), "apply_url": job.apply_url,
                        "source": job.source, "source_attribution": job.source_attribution, "source_url": job.job_url,
                        "employer_url": job.employer_url or None, "career_status": qualification.get("career_status"),
                        "eligibility_status": qualification.get("eligibility_status"), "freshness": qualification.get("freshness"),
                        "original_posted_at": job.original_posted_at.isoformat() if job.original_posted_at else None,
                        "publication_basis": job.publication_basis, "provenance": job.provenance,
                        "published_at": job.published_at.isoformat() if job.published_at else None,
                        "preparation": row["preparation_status"] or "NOT_STARTED", "submission": row["submission_status"] or "NOT_ATTEMPTED"})
                print(json.dumps(rows, indent=2))
        elif args.command == "prepare-job":
            print(json.dumps(engine.prepare_discovered(args.batch, args.applicant, args.job, review_only=args.review_only, progress=print), indent=2))
        elif args.command == "demo":
            if args.env != "dev":
                raise ValueError("The synthetic demo is restricted to development.")
            demo(engine, args.repeat)
        elif args.command == "prepare":
            job = JobInput(company=args.company, title=args.title, url=args.url,
                           description=args.jd.read_text(encoding="utf-8-sig"))
            print(json.dumps(engine.prepare(args.applicant, job, retry=args.retry, progress=print), indent=2))
        elif args.command == "history":
            print(json.dumps(engine.db.history(args.applicant), indent=2))
        elif args.command == "export":
            print(export_excel(engine.workspace, engine.db, args.applicant))
        elif args.command == "approve":
            engine.approve(args.application, args.applicant, args.reviewed_by)
            print("READY for manual use. No employer submission occurred.")
            print(export_excel(engine.workspace, engine.db, args.applicant))
        elif args.command == "recover":
            engine.recover(args.application, args.applicant)
            print("Interrupted preparation marked FAILED. Explicit retry creates a new run.")
        return 0
    except (ValueError, RuntimeError, OSError) as error:
        print("Error: " + str(error), file=sys.stderr)
        return 1
