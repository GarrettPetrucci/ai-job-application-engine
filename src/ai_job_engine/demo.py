"""Replay fictional postings through the adapted V3 preparation components."""
from datetime import datetime
from importlib.resources import as_file, files
import json
from pathlib import Path

from .config import Workspace
from .database import Database, digest
from .discovery import normalize_greenhouse, normalize_lever, normalize_posting
from .documents import create_documents
from .evidence import import_bank, load_facts, retrieve
from .models import Claim, JobInput, Profile, Role, SearchPreferences, SourceSpec
from .providers import DemoWriter, DeterministicAnalyzer, local_draft_schema, writing_input
from .qualification import evaluate
from .validation import validate_analysis, validate_draft


FIXTURE_DIR = files(__package__).joinpath("fixtures")
FIXTURE_TIME = datetime.fromisoformat("2030-06-05T13:00:00+00:00")
NORMALIZERS = {"ashby": normalize_posting, "greenhouse": normalize_greenhouse, "lever": normalize_lever}
OWNER = "00000000-0000-4000-8000-000000000001"


def synthetic_profile():
    return Profile(
        id=OWNER, name="Example Applicant", email="applicant@example.test", location="Portland, OR",
        roles=[Role(employer="Harbor Workshop", title="Reporting Analyst", dates="Jan 2028 - Present")],
        search_preferences=SearchPreferences(
            target_titles=["data engineer", "analytics engineer", "data platform engineer"],
            location_priorities=[["Portland, OR"]]),
    )


def ingest_fixtures(db, batch_id, profile):
    rows = json.loads(FIXTURE_DIR.joinpath("postings.json").read_text(encoding="utf-8"))
    jobs = {}
    outcomes = {"input_rows": len(rows), "normalized": 0, "duplicates": 0, "retained_observations": 0,
                "unlisted": 0, "malformed": 0}
    seen = set()
    for row in rows:
        if "replay_of" in row:
            payload = {**rows[row["replay_of"]]["payload"], **row.get("override", {})}
        else:
            payload = row["payload"]
        if payload.get("isListed") is False:
            outcomes["unlisted"] += 1
            continue
        spec = SourceSpec(source=row["source"], board=row["board"], company=row["company"])
        try:
            job = NORMALIZERS[spec.source](payload, spec, datetime.fromisoformat(row["observed"]))
        except (ValueError, KeyError, TypeError):
            outcomes["malformed"] += 1
            continue
        outcomes["normalized"] += 1
        job_id, observation_id = db.ingest_discovered(batch_id, profile.id, job)
        if observation_id in seen:
            outcomes["duplicates"] += 1
        seen.add(observation_id)
        entry = jobs.setdefault(job_id, {"posting": job, "observation_ids": []})
        if observation_id not in entry["observation_ids"]:
            entry["observation_ids"].append(observation_id)
    outcomes["retained_observations"] = len(seen)
    outcomes["unique_jobs"] = len(jobs)
    return jobs, outcomes


def prepare(db, workspace, profile, revision_id, batch_id, job_id, posting, facts):
    job = JobInput(company=posting.company, title=posting.title, description=posting.description, url=posting.job_url)
    app_id = db.bind_application(profile.id, batch_id, job_id)
    run_id = db.start_run(app_id, profile.id, revision_id, DemoWriter.metadata, profile_snapshot=profile.model_dump_json())
    try:
        analysis = DeterministicAnalyzer().analyze(job)
        validate_analysis(analysis, job.description)
        selected = retrieve(facts, analysis, job.description, role_title=job.title)
        request = json.loads(writing_input(job, profile, analysis, selected))
        schema = local_draft_schema(profile, selected)
        draft = DemoWriter().write(job, profile, analysis, selected)
        report = validate_draft(draft, profile, selected, job=job)
        sample = Claim(text="Built SQL ingestion for 9,000,000 records using Kubernetes.",
                       fact_ids=draft.summary.fact_ids)
        rejected = validate_draft(draft.model_copy(update={"summary": sample}), profile, selected, job=job)
        db.save_stage(run_id, "analysis_json", analysis.model_dump())
        db.save_stage(run_id, "selected_fact_ids_json", [f.id for f in selected])
        db.save_stage(run_id, "draft_json", draft.model_dump())
        db.save_stage(run_id, "validation_json", report.model_dump())
        if report.outcome != "PASS" or rejected.outcome != "HARD_FAIL":
            raise ValueError("Synthetic grounding checks returned an unexpected result.")
        products = create_documents(workspace.path("applications", app_id, run_id), profile, job, draft)
        db.complete(app_id, run_id, [
            (kind, path.relative_to(workspace.root).as_posix(), digest(path.read_bytes()))
            for kind, path in products.items()
        ])
        db.event(app_id, run_id, "package", "Validated local documents recorded")
    except Exception as error:
        db.fail(app_id, run_id, str(error))
        raise
    return {
        "company": job.company, "title": job.title, "provider": DemoWriter.metadata["model"],
        "status": db.application(app_id, profile.id)["status"],
        "outcome": report.outcome, "rejected_outcome": rejected.outcome,
        "rejected_issues": [issue.model_dump() for issue in rejected.issues],
        "selected_facts": [f.model_dump() for f in selected],
        "claims": [draft.summary.model_dump(), *[c.model_dump() for c in draft.skills]],
        "documents": db.documents(run_id, profile.id),
        "schema_field_count": len(schema["properties"]), "request_has_contact": profile.email in json.dumps(request),
    }


def run_demo(output: Path):
    """Use a new work directory for each run and return a presentation-safe report."""
    if output.exists():
        raise ValueError("Choose a new fixture work directory.")
    profile = synthetic_profile()
    workspace = Workspace(output)
    workspace.initialize()
    db = Database(workspace.database)
    db.initialize()
    with as_file(FIXTURE_DIR.joinpath("evidence.md")) as source:
        revision = import_bank(workspace, db, profile, source, "Synthetic fixture")
    revision, facts = load_facts(workspace, db, profile.id, revision)
    batch_id = db.create_discovery_batch(profile.id, revision, profile, profile.search_preferences, "test")
    db.claim_discovery(batch_id, profile.id, "fixture-replay")
    try:
        jobs, intake = ingest_fixtures(db, batch_id, profile)
        results = []
        for job_id, entry in jobs.items():
            job = entry["posting"]
            result = evaluate(job, profile, facts, profile.search_preferences, clock=lambda: FIXTURE_TIME)
            db.save_qualification(batch_id, job_id, result)
            saved = db.qualification_result(batch_id, job_id)
            results.append({
                "company": job.company, "title": job.title, "source": job.source,
                "observation_count": len(entry["observation_ids"]), "result": saved.model_dump(),
            })
        db.finish_discovery(batch_id, "fixture-replay", "COMPLETED")
    except Exception:
        db.finish_discovery(batch_id, "fixture-replay", "FAILED", "Fixture replay failed.")
        raise
    selected_id, selected = next(iter(jobs.items()))
    package = prepare(db, workspace, profile, revision, batch_id, selected_id, selected["posting"], facts)
    return {"intake": intake, "jobs": results, "package": package, "network_requests": 0}
