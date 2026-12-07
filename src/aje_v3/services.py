"""Independently authored mailbox, posting, and form fixtures."""
from base64 import urlsafe_b64encode
from datetime import datetime, timezone
from email.utils import format_datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import re
from threading import Event, Lock, Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .discovery import GreenhouseSource, PublicJobSources, PublicSource
from .job_alerts import JobAlertSource
from .offline import disabled_transport
from .posting_resolution import PostingResolver
from .providers import DemoWriter


EMAIL = "candidate@example.test"
DESCRIPTION = """Responsibilities
Build and maintain Python and SQL data pipelines. Validate incoming datasets and write automated tests for transformations.
Qualifications
Experience building Python workflows for SQL systems and data validation."""
BANK = """# Example Applicant - Synthetic Career Bank

# Example Transit Lab

## Data quality pipeline
### Contributions
Built Python and SQL data pipelines to validate incoming transportation records, transform source data, and publish clean reporting tables for a fictional transit research lab. Added automated tests to check record counts, stable identifiers, valid date values, missing fields, duplicate events, and consistency between intake and reporting. Investigated incorrect source values using sample records and documented the actions to take when the next import failed. Reviewed transformation logic with another analyst, reproduced data discrepancies with small fixtures, and used the resulting checks to keep dashboards aligned with the source totals. Worked with analysts to trace recurring errors to the upstream field mapping and corrected the mapping before refreshing the reporting tables.

## Reporting ingestion
### Contributions
Developed SQL transformations and Python ingestion scripts for synthetic transit records. Designed staging tables and keyed transformations, documented the assumptions, and added automated tests for rejected records and repeated imports. Maintained the reporting workflow and used validation results to isolate timestamp discrepancies before making data available to analysts.
"""


class Posting:
    def __init__(self, number, company, board, *, title="Data Engineer", form="complete", parent=""):
        self.number, self.company, self.board = number, company, board
        self.title, self.form, self.parent = title, form, parent

    @property
    def url(self):
        return f"https://job-boards.greenhouse.io/{self.board}/jobs/{self.number}"

    @property
    def path(self):
        return f"/forms/{self.number}"


POSTINGS = (
    Posting(640101, "Alder Metric Works", "portfolio-alder-metric"),
    Posting(640102, "Juniper Signal Lab", "portfolio-juniper-signal", form="partial", parent="Tern Harbor Group"),
    Posting(640103, "Copper Current Studio", "portfolio-copper-current", form="unsupported"),
    Posting(640104, "Mica Transit Systems", "portfolio-mica-transit", form="ambiguity"),
    Posting(640105, "Mica Transit Systems", "portfolio-mica-transit", form="ambiguity"),
    Posting(640106, "Birch Ledger Works", "portfolio-birch-ledger", form="cooldown"),
    Posting(640107, "Sable Ridge Research", "portfolio-sable-ridge", title="Analytics Engineer", form="revision"),
    Posting(640108, "Opal Measure Lab", "portfolio-opal-measure", title="Senior Physics Researcher", form="excluded"),
)
LIVE_FORMS = {item.path: item for item in POSTINGS if item.form in {"complete", "partial", "unsupported"}}


def message(identifier, sender, subject, body, *, html=False):
    domain = sender.rsplit("@", 1)[1]
    now = datetime.now(timezone.utc)
    headers = {
        "From": sender, "To": EMAIL, "Subject": subject, "Date": format_datetime(now),
        "Message-ID": f"<{identifier}@example.test>",
        "Authentication-Results": f"mx.google.com; dkim=pass header.i=@{domain}; dmarc=pass header.from={domain}",
    }
    return {
        "id": identifier, "internalDate": str(int(now.timestamp() * 1000)),
        "payload": {"mimeType": "text/html" if html else "text/plain",
                    "headers": [{"name": name, "value": value} for name, value in headers.items()],
                    "body": {"data": urlsafe_b64encode(body.encode()).decode()}},
    }


def listing(identifier, title, company):
    return (f'<p><a href="https://www.linkedin.com/jobs/view/{identifier}/">'
            f'{escape(title)} at {escape(company)} | Portland, OR | Full-time</a></p>'
            '<p>Excerpt: Build Python and SQL data pipelines and validate reporting data.</p>')


class FixtureMailbox:
    def __init__(self):
        self.lock = Lock()
        self.cancel = Event()
        self.receipts = []
        rows = [listing(7532000 + i, item.title, item.company) for i, item in enumerate(POSTINGS) if item.form not in {"revision"} and item.number != 640105]
        rows.append(listing(7532011, "Analytics Engineer", "Sable Ridge Research"))
        sender = "jobs-noreply@linkedin.com"
        self.alerts = [
            message("fixture-alert-1", sender, "Job alert for Data Engineer", "".join(rows[:3]), html=True),
            message("fixture-alert-2", sender, "New jobs for data engineering", rows[0] + "".join(rows[3:]), html=True),
            message("fixture-alert-malformed", sender, "Job alert for Data Engineer",
                    '<a href="https://www.linkedin.com/jobs/view/7532099/">Apply now</a>', html=True),
        ]

    def status(self):
        return {"connected": True, "configured": True, "email": EMAIL, "status": "Synthetic fixture mailbox"}

    def job_alert_messages(self, query, processed, *, enabled):
        for alert in self.alerts:
            if enabled() and not processed(alert["id"]):
                yield alert["id"], alert

    def messages(self, query, *, seen=None):
        with self.lock:
            results = [item for item in self.receipts if seen is None or item["id"] not in seen]
        if seen is not None:
            seen.update(item["id"] for item in results)
        return results

    def ambiguous_receipt(self):
        body = "We received your application.\nEmployer: Juniper Signal Lab\n"
        with self.lock:
            self.receipts.append(message("fixture-receipt-ambiguous", "no-reply@us.greenhouse-mail.io",
                                         "Application received", body))

    def acknowledge(self, requisition):
        posting = next(item for item in LIVE_FORMS.values() if item.number == int(requisition))
        employer = posting.parent or posting.company
        body = (f"We received your application for the {posting.title} position at {employer}.\n"
                f"Employer: {employer}\nRequisition ID: {posting.number}\n{posting.url}")
        with self.lock:
            self.receipts.append(message(f"fixture-receipt-{requisition}", "no-reply@us.greenhouse-mail.io",
                                         "Application received", body))


class FixturePostingTransport:
    def __init__(self):
        self.calls = []
        self.boards = {item.board: item.company for item in POSTINGS}

    def __call__(self, request, timeout):
        url = urlsplit(request.full_url)
        self.calls.append((request.get_method(), url.netloc, url.path))
        if url.scheme == "https" and url.netloc == "sable-ridge.example.com":
            if url.path == "/robots.txt":
                return BytesIO(b"User-agent: *\nAllow: /\n")
            if url.path == "/sable-ridge":
                return BytesIO(b"<h1>Sable Ridge Research</h1><p>Career announcements are listed separately.</p>")
        if url.scheme != "https" or url.netloc != "boards-api.greenhouse.io":
            return disabled_transport()
        parts = url.path.strip("/").split("/")
        if len(parts) < 3 or parts[:2] != ["v1", "boards"] or parts[2] not in self.boards:
            raise HTTPError(request.full_url, 404, "Unknown synthetic posting", {}, None)
        board = parts[2]
        candidates = [item for item in POSTINGS if item.board == board]
        if candidates[0].form == "cooldown":
            raise HTTPError(request.full_url, 429, "Synthetic provider cooldown", {"Retry-After": "120"}, None)
        def packed(item):
            return {"id": item.number, "title": item.title, "absolute_url": item.url,
                    "location": {"name": "Portland, OR"}, "internal_job_id": item.number}
        if len(parts) == 3:
            result = {"name": self.boards[board]}
        elif len(parts) == 4 and parts[3] == "jobs":
            result = {"jobs": [packed(item) for item in candidates], "meta": {"total": len(candidates)}}
        elif len(parts) == 5 and parts[3] == "jobs":
            item = next((item for item in candidates if str(item.number) == parts[4]), None)
            if not item:
                raise HTTPError(request.full_url, 404, "Unknown synthetic requisition", {}, None)
            result = {**packed(item), "content": DESCRIPTION,
                      "hiringOrganization": {"name": item.company, "parentOrganization": {"name": item.parent}},
                      "metadata": [{"name": "Employment Type", "value": "Full-time"}]}
        else:
            return disabled_transport()
        return BytesIO(json.dumps(result).encode())


class FixtureGreenhouse(GreenhouseSource):
    # Let the 429 fixture exercise the original provider cooldown while
    # isolating it from unrelated successful fixtures.
    def __init__(self, transport):
        super().__init__(transport=transport, is_live=False)
        self.limited = GreenhouseSource(transport=transport, is_live=False)

    def get_json(self, url, *args, **kwargs):
        if '/portfolio-birch-ledger' in url:
            self.limited.checkpoint = self.checkpoint
            return self.limited.get_json(url, *args, **kwargs)
        return super().get_json(url, *args, **kwargs)


def fixture_sources(engine, owner, mailbox, transport):
    alerts = JobAlertSource(
        reader=lambda: mailbox, days=lambda: 7, enabled=lambda board: board == "linkedin",
        processed=lambda key: engine.db.alert_processed(owner, key),
        remember=lambda key: engine.db.remember_alert(owner, key),
    )
    alerts.is_live = False
    sources = PublicJobSources({"greenhouse": FixtureGreenhouse(transport)},
                               alert_source=alerts)
    registry = {re.sub("[^a-z0-9]", "", item.company.lower()): [item.url.rsplit("/jobs/", 1)[0]]
                for item in POSTINGS}
    registry["sableridgeresearch"] = ["https://sable-ridge.example.com/sable-ridge"]
    engine.fixture_resolver = PostingResolver(
        sources, registry=registry, web_factory=lambda: PublicSource(transport=transport, is_live=False),
    )
    return sources


class ScriptedWriter(DemoWriter):
    metadata = {"provider": "synthetic", "model": "scripted-evidence-v1"}

    def __init__(self):
        self.revision_context = {}
        self.fail_for = set()

    def write_cover_letter(self, job, profile, analysis, facts):
        return self.write(job, profile, analysis, facts).letter

    def write(self, job, profile, analysis, facts):
        draft = super().write(job, profile, analysis, facts)
        if job.company in self.fail_for or (job.company == "Juniper Signal Lab" and not self.revision_context):
            unsupported = draft.summary.model_copy(update={"text": "Managed 900 Kubernetes clusters."})
            return draft.model_copy(update={"summary": unsupported})
        return draft


def form_html(item):
    company, title = escape(item.company), escape(item.title)
    header = f"<h1>{company}</h1><h2>{title}</h2><p>Synthetic local application form</p>"
    if item.form == "unsupported":
        body = "<p>This fixture shows a job page with no accessible application form.</p>"
    else:
        extra = ('<label>Cover letter <input type="file" name="cover_letter" accept=".docx" required></label>'
                 '<label>Describe a project unique to this team <textarea name="team_answer" required></textarea></label>'
                 if item.form == "partial" else "")
        body = f"""
<form method="post" action="{item.path}">
<label>First name <input name="first_name" required></label>
<label>Last name <input name="last_name" required></label>
<label>Email address <input name="email" type="email" required></label>
<label>Resume <input name="resume" type="file" accept=".docx" required></label>
{extra}
<button id="complete-fixture" type="submit" disabled>Complete synthetic application</button>
</form>
<p role="status" id="fixture-status">Waiting for applicant review.</p>
<script>
document.querySelector("form").addEventListener("submit", (event) => {{
    event.preventDefault();
    const button = document.querySelector("#complete-fixture");
    if (!button.disabled) {{
        document.documentElement.dataset.fixtureCompleted = "yes";
        document.querySelector("#fixture-status").textContent = "Synthetic completion recorded locally.";
        button.disabled = true;
    }}
}});
</script>"""
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><title>{title} | {company}</title>
<style>
body{{font:16px/1.55 system-ui;background:#f2f6fb;color:#122641;margin:0}}
main{{max-width:650px;margin:40px auto;padding:24px 36px;background:white;border:1px solid #c9d7ea;border-radius:12px}}
h1,h2{{margin:0}} label{{display:block;margin:13px 0}} input,textarea{{display:block;padding:7px;width:95%}}
button{{padding:10px 15px;border:0;border-radius:5px;background:#1559b1;color:white}} button:disabled{{opacity:.52}}
</style><main>{header}{body}</main></html>"""


class FormServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), FormRequest)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.thread = Thread(target=self.serve_forever, name="fixture-forms", daemon=True)

    def check(self, job):
        item = next((item for item in LIVE_FORMS.values() if job["apply_url"] == item.url), None)
        result = {"checked_at": datetime.now(timezone.utc).isoformat(), "elapsed_seconds": 0}
        if not item:
            return {**result, "usable": False, "reason": "No matching local form fixture.",
                    "category": "Unsupported Application"}
        return {**result, "usable": True, "direct_url": self.origin + item.path, "adaptive": True}


class FormRequest(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}" or self.path not in LIVE_FORMS:
            self.send_error(404)
            return
        body = form_html(LIVE_FORMS[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; form-action 'none'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.send_error(405, "Fixture writes are DOM events only")
