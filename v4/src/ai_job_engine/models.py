"""Validated data contracts shared by storage, providers and documents."""
from enum import Enum
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Role(Model):
    employer: str = Field(min_length=1)
    title: str = Field(min_length=1)
    dates: str = Field(min_length=1)
    location: str = ""


class Education(Model):
    degree: str = Field(min_length=1)
    school: str = Field(min_length=1)
    year: str = ""
    location: str = ""
    gpa: str = ""


DiscoveryProvider = Literal["ashby", "greenhouse", "lever", "himalayas", "remotive", "remoteok", "jobicy",
                            "adzuna", "nyc", "smartrecruiters", "job_alert", "manual"]


class SourceSpec(Model):
    source: DiscoveryProvider = "ashby"
    board: str = Field(pattern=r"^[A-Za-z0-9_-]{1,80}$")
    company: str = Field(min_length=1, max_length=200)
    query: str = Field(default="", max_length=120)
    country: str = "US"
    location: str = Field(default="", max_length=120)
    category: str = Field(default="", max_length=80)
    seniority: Literal["", "Entry-level,Mid-level"] = ""
    posting_id: str = Field(default="", pattern=r"^[a-fA-F0-9-]{0,40}$")
    max_pages: int = Field(default=3, ge=1, le=10)

    @property
    def cache_key(self):
        # Retain existing Ashby recovery keys; namespace additional ATS boards.
        return self.board if self.source == "ashby" else self.source + ":" + self.board


# Kept in the existing notes field so older owning GUIs can still read the
# applicant record without a profile-schema migration or a forced restart.
EMPLOYMENT_PREFERENCE_NOTE = 'Employment type policy: permanent full-time is strongly preferred; contract, temporary, part-time and unconfirmed employment are allowed when otherwise qualified.'
FULL_TIME_ONLY_NOTE = 'Employment commitment policy: full-time only; permanent or fixed-term arrangements may qualify when full-time commitment is established.'
DISCOVERY_BATCH_LIMIT = 250
DISCOVERY_EMPLOYER_LIMIT = 25
MARKET_SEARCH_SOURCES = frozenset({"jobicy", "adzuna", "remotive", "himalayas", "nyc", "job_alert"})
AUTOMATIC_DOCUMENT_PREPARATION_NOTE = 'Document preparation policy: automatically clear factually validated, quality-checked tailored documents for employer preparation and uploads, including optional cover letters, without personal document approval. Human Handoff final submission remains manual; Autopilot stays OFF.'


class SearchPreferences(Model):
    # Empty defaults intentionally do not assign the primary applicant's search
    # to a new applicant. Each applicant must configure their own search.
    target_titles: list[str] = Field(default_factory=list, max_length=30)
    adjacent_titles: list[str] = Field(default_factory=list, max_length=20)
    career_focus: Literal["configured", "engineering_transition"] = "configured"
    location_priorities: list[list[str]] = Field(default_factory=list, max_length=5)
    include_us_remote: bool = False
    workplaces: list[Literal["Remote", "Hybrid", "OnSite"]] = Field(default_factory=lambda: ["Remote", "Hybrid", "OnSite"])
    workplace_priority: list[Literal["Remote", "Hybrid", "OnSite"]] = Field(default_factory=list)
    preferred_start_hour_eastern: int | None = Field(default=None, ge=0, le=23)
    salary_attractive_min: int | None = Field(default=None, ge=0)
    salary_ideal_min: int | None = Field(default=None, ge=0)
    approved_remote_residences: list[str] = Field(default_factory=list)
    preference_notes: list[str] = Field(default_factory=list)
    sources: list[SourceSpec] = Field(default_factory=list, max_length=60)
    disabled_sources: list[DiscoveryProvider] = Field(default_factory=list)
    discover_job_alerts: bool = False
    job_alert_providers: list[Literal["linkedin", "indeed", "glassdoor", "ziprecruiter"]] = Field(default_factory=list)
    job_alert_lookback_days: int = Field(default=7, ge=1, le=14)
    # A scheduling batch size, not a daily application limit.
    max_qualified: int = Field(default=50, ge=1)
    max_discovery_jobs: int = Field(default=DISCOVERY_BATCH_LIMIT, ge=1, le=5000)

    @property
    def discovery_batch_limit(self):
        # Saved preferences from older versions can still contain a larger cap.
        return min(self.max_discovery_jobs, DISCOVERY_BATCH_LIMIT)
    preparation_workers: int = Field(default=5, ge=1, le=5)
    recent_days: int = Field(default=7, ge=1, le=30)
    stale_days: int = Field(default=30, ge=7, le=365)

    @property
    def employment_type_is_preference(self):
        return EMPLOYMENT_PREFERENCE_NOTE in self.preference_notes

    @property
    def full_time_only(self):
        return FULL_TIME_ONLY_NOTE in self.preference_notes

    def with_full_time_only(self,enabled=True):
        notes=[n for n in self.preference_notes if n not in {FULL_TIME_ONLY_NOTE,EMPLOYMENT_PREFERENCE_NOTE}]
        if enabled:notes.append(FULL_TIME_ONLY_NOTE)
        return self.model_copy(update={'preference_notes':notes})

    @property
    def automatic_document_preparation(self):
        return AUTOMATIC_DOCUMENT_PREPARATION_NOTE in self.preference_notes

    def with_employment_type_preference(self,allow_other):
        notes=[('Compensation is never an eligibility gate.' if n=='Permanent full-time only; no contract or contract-to-hire. Compensation is never an eligibility gate.' else n)
               for n in self.preference_notes if n not in {EMPLOYMENT_PREFERENCE_NOTE,FULL_TIME_ONLY_NOTE}]
        if allow_other:notes.append(EMPLOYMENT_PREFERENCE_NOTE)
        return self.model_copy(update={'preference_notes':list(dict.fromkeys(notes))})

    def check_ready(self):
        if not self.target_titles or not self.sources or not (self.location_priorities or self.include_us_remote):
            raise ValueError("Configure this applicant's target roles, locations and discovery sources before starting.")
        if self.stale_days < self.recent_days:
            raise ValueError("The stale-posting threshold must not precede the recent-posting threshold.")
        if len({s.cache_key.casefold() for s in self.sources}) != len(self.sources):
            raise ValueError("Each discovery source/search key must appear only once in search preferences.")


class WritingVoice(Model):
    tone: str = Field(default="Professional, direct, clear, confident without exaggeration", max_length=500)
    preferences: list[str] = Field(default_factory=list, max_length=10)
    # Optional applicant-approved style data, never a source of experience.
    cover_letter_exemplar: str = Field(default="", max_length=6000)


class ApplicantAnswer(Model):
    id: str = Field(default_factory=lambda: str(uuid4()))
    applicant_id: str
    meaning: str = Field(pattern=r'^[a-z][a-z0-9_.]{0,119}$')
    question: str = Field(min_length=1, max_length=3000)
    response: str = Field(min_length=1, max_length=6000)
    response_kind: Literal['boolean','text','number','policy'] = 'text'
    status: Literal['DRAFT','APPROVED','INACTIVE'] = 'DRAFT'
    auto_reuse: bool = False
    scope_application_id: str = ''
    provenance: str = Field(min_length=1, max_length=2000)
    approved_by: str = ''
    revision: int = Field(default=0, ge=0)

    @model_validator(mode='after')
    def approved_response(self):
        import re
        if self.status=='APPROVED' and not self.approved_by:
            raise ValueError('An approved answer requires an explicit approving person.')
        if self.response_kind=='boolean' and self.response not in {'Yes','No'}:
            raise ValueError('Boolean answers must be Yes or No.')
        if self.response_kind=='number' and not re.fullmatch(r'\d+(?:\.\d+)?',self.response):
            raise ValueError('Numeric answers must contain only a nonnegative number.')
        monetary=bool(re.search(r'\$\s*\d|\b\d[\d,]*(?:\.\d+)?\s*k\b|^\s*\d[\d,]*(?:\.\d+)?\s*(?:USD|per year|annually|yearly)?\s*$',self.response,re.I))
        if (self.meaning=='salary_numeric' or (self.meaning!='salary_minimum' and re.search(r'\b(?:salary|compensation|pay|wage)\b',self.question,re.I)
            and monetary)) and not self.scope_application_id:
            raise ValueError('Numeric salary expectations must be scoped to one application.')
        if re.search(r'password|passcode|one.time (?:code|password)|api.?key|access.?token|refresh.?token|login credentials',
                     self.question+' '+self.meaning,re.I) or re.search(r'\b(?:sk-[A-Za-z0-9]{12,}|Bearer\s+\S+)',self.response):
            raise ValueError('The Answer Bank cannot store passwords or employer credentials.')
        return self


class Profile(Model):
    # Storage locator only; private values never enter profile/writer snapshots.
    _private_profile_path: str = PrivateAttr(default='')
    id: str
    name: str = Field(min_length=1)
    email: str = ""
    phone: str = ""
    location: str = ""
    linkedin: str = ""
    github: str = ""
    roles: list[Role] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    search_preferences: SearchPreferences = Field(default_factory=SearchPreferences)
    # Explicit applicant-confirmed gaps only. Absence from the living bank is unknown.
    confirmed_skill_gaps: list[str] = Field(default_factory=list)
    writing_voice: WritingVoice = Field(default_factory=WritingVoice)

    @field_validator("github")
    @classmethod
    def github_url(cls, value):
        import re
        if value and not re.fullmatch(r"https://github\.com/[A-Za-z0-9-]{1,39}/?", value):
            raise ValueError("GitHub must be an approved HTTPS profile URL without credentials or query parameters.")
        return value.rstrip("/")

    @field_validator("id")
    @classmethod
    def uuid_id(cls, value):
        return str(UUID(value))


class Fact(Model):
    id: str
    applicant_id: str
    revision_id: str
    employer: str
    project: str
    section: str
    text: str = Field(min_length=1)
    source_line: int
    personal: bool = False
    status: Literal["completed", "in_progress", "planned"] = "completed"


class JobInput(Model):
    company: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=30, max_length=80000)
    url: str = Field(default="", max_length=2000)


class Requirement(Model):
    phrase: str = Field(min_length=1)
    priority: Literal["required", "preferred", "context"]


class Analysis(Model):
    requirements: list[Requirement] = Field(min_length=1, max_length=25)
    keywords: list[str] = Field(min_length=1, max_length=30)


class Claim(Model):
    text: str = Field(min_length=1, max_length=1500)
    fact_ids: list[str] = Field(min_length=1, max_length=12)


class Experience(Model):
    employer: str
    bullets: list[Claim] = Field(min_length=1, max_length=5)


class Project(Model):
    name: str
    bullets: list[Claim] = Field(min_length=1, max_length=3)


class Draft(Model):
    summary: Claim
    skills: list[Claim] = Field(min_length=1, max_length=12)
    experience: list[Experience] = Field(default_factory=list, max_length=4)
    projects: list[Project] = Field(default_factory=list, max_length=3)
    letter: list[Claim] = Field(min_length=3, max_length=5)
    page_target: Literal[1, 2] = 1
    two_page_reason: str = ""


class CoverLetterDraft(Model):
    letter: list[Claim] = Field(min_length=3, max_length=5)


class Issue(Model):
    severity: Literal["REVIEW", "HARD_FAIL"]
    rule: str
    message: str
    quote: str = ""


class Report(Model):
    outcome: Literal["PASS", "REVIEW", "HARD_FAIL"]
    issues: list[Issue]


class DiscoveredJob(Model):
    source: DiscoveryProvider = "ashby"
    source_id: str = Field(min_length=1)
    requisition_id: str = ""
    board: str
    company: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=30, max_length=200000)
    description_quality: Literal["full", "snippet", "unavailable"] = "full"
    location: str = ""
    locations: list[str] = Field(default_factory=list)
    countries: list[str] = Field(default_factory=list)
    location_details: list[dict[str, str]] = Field(default_factory=list)
    workplace: Literal["Remote", "Hybrid", "OnSite", "Unknown"] = "Unknown"
    employment_type: str = "Unknown"
    job_url: str
    apply_url: str
    employer_url: str = ""
    employer_requisition_id: str = ""
    source_attribution: str = ""
    provenance: dict[str, str] = Field(default_factory=dict)
    remote_scope: Literal["Unknown", "Countries", "Worldwide"] = "Unknown"
    timezone_restrictions: list[float] = Field(default_factory=list)
    expires_at: datetime | None = None
    published_at: datetime | None = None
    publication_basis: str = "Not supplied"
    original_posted_at: datetime | None = None
    original_posting_evidence: str = ""
    source_updated_at: datetime | None = None
    source_created_at: datetime | None = None
    metadata_notes: list[str] = Field(default_factory=list)
    fetched_at: datetime
    salary: str = ""
    warnings: list[str] = Field(default_factory=list)


class RequirementAssessment(Model):
    quote: str
    priority: Literal["required", "preferred"]
    matched: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)
    confirmed_gaps: list[str] = Field(default_factory=list)
    fact_ids: list[str] = Field(default_factory=list)
    alternatives: list[list[str]] = Field(default_factory=list)
    transferable: list[str] = Field(default_factory=list)


class Qualification(Model):
    outcome: Literal["Confident", "Target", "Reach", "Super Reach", "Rejected", "Needs Review"]
    score: int | None = Field(ge=0, le=100)
    reasons: list[str]
    requirements: list[RequirementAssessment] = Field(default_factory=list)
    matched_skills: list[str] = Field(default_factory=list)
    missing_skills: list[str] = Field(default_factory=list)
    unknown_skills: list[str] = Field(default_factory=list)
    confirmed_gaps: list[str] = Field(default_factory=list)
    unverified: list[str] = Field(default_factory=list)
    location_priority: int = 99
    age_days: int | None = None
    freshness: str = "Unknown"
    career_status: Literal["Eligible", "Excluded", "Needs Review"] = "Needs Review"
    career_evidence: list[str] = Field(default_factory=list)
    geography_status: Literal["Eligible", "Excluded", "Needs Review"] = "Needs Review"
    eligibility_status: Literal["Eligible", "Excluded", "Needs Review"] = "Needs Review"
    eligibility_issues: list[str] = Field(default_factory=list)
    preference_notes: list[str] = Field(default_factory=list)
    workplace_preference_rank: int = 0
    schedule_preference_penalty: int = 0
    compensation_preference_rank: int = 0
    employment_preference_rank: int = 0
    version: str = "engineering-qualification-v17"


class SubmissionStatus(str, Enum):
    SUBMITTED = "Submitted / Awaiting Response"
    CONFIRMED = "Confirmation Received"
    ASSESSMENT = "Assessment Requested"
    INTERVIEW_REQUESTED = "Interview Requested"
    INTERVIEW_SCHEDULED = "Interview Scheduled"
    INTERVIEW_COMPLETED = "Interview Completed"
    REJECTED = "Rejected"
    OFFER = "Offer Received"
    WITHDRAWN = "Withdrawn"
    REVIEW = "Other / Needs Review"


class Status(str, Enum):
    DRAFT = "DRAFT"
    PREPARING = "PREPARING"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    READY = "READY"
    FAILED = "FAILED"


TRANSITIONS = {
    Status.DRAFT: {Status.PREPARING},
    Status.PREPARING: {Status.NEEDS_REVIEW, Status.FAILED},
    Status.NEEDS_REVIEW: {Status.READY, Status.PREPARING},
    Status.READY: {Status.PREPARING},
    Status.FAILED: {Status.PREPARING},
}
