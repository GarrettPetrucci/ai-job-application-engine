"""Read-only local view over an already-completed synthetic run."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html import escape
from importlib.resources import files
from urllib.parse import urlsplit


def layout(name, intro, body, current):
    links = []
    for url, label in [("/", "Pipeline run"), ("/grounding", "Grounding review")]:
        state = ' aria-current="page"' if current == url else ""
        links.append(f'<a href="{url}"{state}>{label}</a>')
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(name)} | AI Job Application Engine</title>
<link rel="stylesheet" href="/style.css"></head>
<body><header><div class="bar">
<a class="brand" href="/"><span class="mark" aria-hidden="true">AJ</span>AI Job Application Engine</a>
<span class="mode">Synthetic data · Offline</span>
</div><nav aria-label="Report">{''.join(links)}</nav></header>
<main><h1>{escape(name)}</h1><p class="intro">{escape(intro)}</p>{body}</main>
</body></html>"""


def pipeline(run):
    intake = run["intake"]
    metrics = "".join(
        f'<div><dt>{label}</dt><dd>{intake[key]}</dd></div>'
        for key, label in [("input_rows", "Fixture rows"), ("unique_jobs", "Unique postings"),
                           ("retained_observations", "Stored observations"), ("duplicates", "Replays deduplicated")]
    )
    rows = []
    for entry in run["jobs"]:
        result = entry["result"]
        matches = ", ".join(result["matched_skills"]) or "None"
        missing = ", ".join(result["missing_skills"]) or "None"
        score = f' · {result["score"]}%' if result["score"] is not None else ""
        rows.append(f"""<tr><th scope="row">{escape(entry["title"])}<small>{escape(entry["company"])}</small></th>
<td>{escape(entry["source"].title())}</td><td>{entry["observation_count"]}</td>
<td>{escape(result["outcome"] + score)}</td><td>{escape(matches)}</td><td>{escape(missing)}</td></tr>""")
    package = run["package"]
    body = f"""
<dl class="metrics">{metrics}</dl>
<section class="panel"><div class="section-head">
<div><h2>Normalized postings</h2><p>Fixture rows replayed through Ashby, Greenhouse, and Lever field mappings.</p></div>
</div><div class="table-scroll"><table>
<thead><tr><th scope="col">Role</th><th scope="col">Source</th><th scope="col">Versions</th>
<th scope="col">Evidence fit</th><th scope="col">Matched</th><th scope="col">Gaps</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table></div>
<p class="note">{intake["unlisted"]} unlisted and {intake["malformed"]} malformed rows skipped.
Fit measures coverage of recognized requirements.</p></section>
<section class="panel package">
<div><h2>Prepared package</h2><p>{escape(package["title"])} at {escape(package["company"])}</p></div>
<div class="package-result"><span class="badge good">{escape(package["outcome"])}</span>
<span>{len(package["documents"])} local DOCX artifacts</span>
<a href="/grounding">Review evidence and decisions →</a></div></section>"""
    return layout("Pipeline run", "From source-shaped JSON to an evidence-checked local application package.", body, "/")


def grounding(run):
    package = run["package"]
    documents = []
    for doc in sorted(package["documents"], key=lambda item: item["kind"], reverse=True):
        label = "Resume" if doc["kind"] == "resume" else "Cover letter"
        documents.append(f'<li><strong>{label}</strong><code>{escape(doc["sha256"][:16])}…</code></li>')
    selected = {item["id"]: item for item in package["selected_facts"]}
    claim = package["claims"][0]
    supporting = selected[claim["fact_ids"][0]]
    issue_text = []
    for item in package["rejected_issues"]:
        issue_text.append(f'<li>{escape(item["message"])}</li>')
    body = f"""
<div class="decisions">
<section class="panel decision"><h2>Supported excerpt</h2><span class="badge good">{escape(package["outcome"])}</span>
<blockquote>{escape(claim["text"])}</blockquote>
<p><strong>Source</strong> {escape(supporting["project"])}<br><code>{escape(supporting["id"])}</code></p></section>
<section class="panel decision"><h2>Unsupported claim</h2><span class="badge bad">{escape(package["rejected_outcome"].replace("_", " "))}</span>
<blockquote>{escape(package["rejected_issues"][0]["quote"])}</blockquote><ul>{''.join(issue_text)}</ul></section>
</div>
<section class="panel receipts"><div class="section-head"><div><h2>Artifact receipt</h2>
<p>SQLite links the approved evidence revision, validation result, and document hashes.</p></div>
<span class="badge neutral">{escape(package["status"].replace("_", " "))}</span></div>
<ul class="hashes">{''.join(documents)}</ul></section>
<p class="note">The fixture writer uses approved excerpts. The structured model request is assembled locally.</p>"""
    return layout("Grounding review", "See which evidence supports the draft and what happens when a claim exceeds it.", body, "/grounding")


def make_server(run, port=0):
    css = files(__package__).joinpath("web/style.css").read_bytes()
    assets = {
        "/": ("text/html; charset=utf-8", pipeline(run).encode()),
        "/grounding": ("text/html; charset=utf-8", grounding(run).encode()),
        "/style.css": ("text/css; charset=utf-8", css),
    }

    class ReviewHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            asset = assets.get(urlsplit(self.path).path)
            if asset is None:
                self.send_error(404)
                return
            content_type, body = asset
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), ReviewHandler)


def serve(run, port):
    with make_server(run, port) as http:
        print(f"Synthetic review at http://127.0.0.1:{http.server_port}", flush=True)
        try:
            http.serve_forever()
        except KeyboardInterrupt:
            pass
