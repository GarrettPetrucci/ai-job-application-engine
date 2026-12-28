"""One source tree, strictly separated runtime roots; no import-time side effects."""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field

from .models import Model, SearchPreferences, FULL_TIME_ONLY_NOTE


# The former workflow: Python writes documents and fills employer forms in its own
# browser. Claude does both now, so the dashboard and command line refuse to start
# it. Saved settings and records are left as they are.
LEGACY_PREPARATION = False
LEGACY_PREPARATION_OFF = ('This older feature is switched off. Claude prepares documents and fills forms '
                          'in the built-in browser. Saved records are unchanged.')


class AISettings(Model):
    operational_since: str = ""  # UTC boundary for the active dashboard; old ledgers remain shared.
    writer: Literal["openai", "chatgpt", "ollama", "demo"] = "openai"
    analyzer: Literal["deterministic", "ollama"] = "deterministic"
    openai_model: str = ""
    chatgpt_model: str = ""
    chatgpt_account_home: str = ""  # Optional reference to an existing DEV account; never copied tokens.
    chatgpt_reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    chatgpt_ollama_fallback: bool = False
    ollama_model: str = "qwen2.5:14b-instruct-q4_K_M"
    ollama_endpoint: str = "http://localhost:11434"
    timeout_seconds: int = Field(default=180, ge=1, le=600)
    retries: int = Field(default=1, ge=0, le=3)
    evidence_limit: int = Field(default=6, ge=1, le=12)
    preparation_enabled: bool = False
    automatic_form_preparation: bool = True
    automatic_document_attachment: bool = True
    retained_application_forms: int = Field(default=4, ge=1, le=8)
    resume_template: str = ""
    resume_template_sha256: str = ""
    resume_template_applicant: str = ""
    verify_rendered_layout: bool = True
    email_confirmation_auto_check: bool = False


class Workspace:
    def __init__(self, home: Path, environment: str = "dev", *, project_root=None):
        if environment not in {"dev", "prod"}:
            raise ValueError("Environment must be dev or prod.")
        self.home = Path(home).resolve()
        self.project_root = Path(project_root).resolve() if project_root is not None else self.home
        self.environment = environment
        self.root = self.home / environment
        # Refuse links/junctions which could join environments or point into V1.
        if self.root.resolve() != self.root:
            raise ValueError("Environment root must not be a symlink or junction.")
        self.application_folders = (self.project_root if environment == 'dev' else self.root) / "Job Applications"

    def path(self, *parts: str) -> Path:
        path = self.root.joinpath(*parts)
        if not path.resolve().is_relative_to(self.root):
            raise ValueError("Runtime path escapes its environment.")
        # Even an internal junction is forbidden for mutable runtime paths.
        current = path
        while current != self.root:
            if current.exists() and current.resolve() != current:
                raise ValueError("Runtime paths must not contain symlinks or junctions.")
            current = current.parent
        return path

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        marker = self.path("environment.json")
        expected = {"environment": self.environment, "schema_version": 1}
        if marker.exists() and json.loads(marker.read_text(encoding="utf-8")) != expected:
            raise ValueError("Environment marker mismatch; refusing shared runtime state.")
        marker.write_text(json.dumps(expected, indent=2), encoding="utf-8")
        for directory in ("profiles", "evidence", "applications", "exports", "answers"):
            self.path(directory).mkdir(exist_ok=True)
        config = self.path("config.json")
        if not config.exists():
            config.write_text(AISettings().model_dump_json(indent=2), encoding="utf-8")

    def settings(self) -> AISettings:
        return AISettings.model_validate_json(self.path("config.json").read_text(encoding="utf-8"))

    def operational_since(self):
        value = self.settings().operational_since
        if not value:
            return ''
        boundary = datetime.fromisoformat(value)
        if not boundary.tzinfo:
            raise ValueError('The operational workspace boundary must include its timezone.')
        return boundary.astimezone(timezone.utc).isoformat()

    def save_settings(self, settings):
        settings = AISettings.model_validate(settings)
        path = self.path("config.json")
        temporary = path.with_name("config." + uuid4().hex + ".tmp")
        try:
            temporary.write_text(settings.model_dump_json(indent=2), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    @property
    def database(self):
        return self.path("applications.sqlite3")


def example_search():
    """Example preferences for the demo and tests; never a global default."""
    return SearchPreferences(
        career_focus="engineering_transition",
        target_titles=["data engineer", "data engineering", "data platform", "ai engineer", "ai engineering",
                       "generative ai", "applied ai", "llm engineer", "machine learning engineer",
                       "analytics engineer", "data integration", "etl developer", "etl engineer", "data warehouse engineer", "genai engineer", "ai ml engineer",
                       "ml engineer", "ml platform", "machine learning platform", "python", "backend engineer", "back-end engineer", "software engineer"],
        adjacent_titles=[],
        location_priorities=[["Chicago", "Evanston"],
                             ["Denver", "Boulder"], ["Austin"]],
        include_us_remote=True,
        workplaces=["Remote", "Hybrid", "OnSite"],
        workplace_priority=["Remote", "Hybrid", "OnSite"],
        preferred_start_hour_eastern=8,
        salary_attractive_min=80000,
        salary_ideal_min=100000,
        approved_remote_residences=["Illinois"],
        preference_notes=[
            FULL_TIME_ONLY_NOTE,
            "Compensation is never an eligibility gate.",
        ],
        sources=[{"source": "himalayas", "board": slug, "company": "Himalayas: " + query,
                  "query": query, "country": "US", "max_pages": 3}
                 for slug, query in (("data-engineering", "Data Engineer"), ("ai-engineering", "AI Engineer"),
                                     ("ml-engineering", "Machine Learning Engineer"), ("backend", "Backend Engineer"),
                                     ("python", "Python Engineer"), ("analytics-engineering", "Analytics Engineer"))] +
        [{"source": "remotive", "board": "public", "company": "Remotive"},
         {"source": "remoteok", "board": "public", "company": "Remote OK"}] +
        [{"source": "greenhouse", "board": "exampleco", "company": "Exampleco"},
         {"source": "lever", "board": "examplelabs", "company": "Example Labs"},
         {"board": "exampleworks", "company": "Example Works"}])
