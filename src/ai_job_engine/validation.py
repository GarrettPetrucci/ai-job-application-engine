"""Deterministic grounding gates; paraphrases require human review.

V1 concepts retained: cited evidence, employer context, numeric checks,
sensitive responsibility terms, and distinct PASS/REVIEW/HARD_FAIL outcomes.
These checks cannot prove arbitrary natural-language entailment.
"""
import re

from .models import Analysis, Draft, Fact, Issue, Profile, Report


VERSION = "grounding-and-writing-v6-attribution-v2"
TOOLS = ("SQL", "SQL Server", "Python", "Power BI", "Tableau", "Excel", "Alteryx", "Teradata",
         "AWS", "Azure", "GCP", "Snowflake", "Docker", "Kubernetes", "Terraform", "Spark",
         "Databricks", "dbt", "PostgreSQL", "MongoDB", "JavaScript", "Java", "Rust", "Scala",
         "TensorFlow", "PyTorch", "RAG", "embeddings", "vector database", "Power Automate")
RESPONSIBILITIES = (("led", "leadership", "leading"), ("managed", "managing", "management"),
                    ("supervised", "supervising", "supervision"), ("mentored", "mentoring"),
                    ("automated", "automation", "automating"), ("deployed", "deployment"),
                    ("certified", "certification"), ("licensed", "license"),
                    ("hired", "recruited", "recruiting"), ("phd", "doctorate", "doctoral"))


def contains(text, phrase):
    return bool(phrase.strip()) and re.search(r"(?<!\w)" + re.escape(" ".join(phrase.casefold().split())) + r"(?!\w)",
                                             " ".join(text.casefold().split())) is not None


def metrics(text):
    pattern = (r"(?<![\w-])(?:(over|more than|at least|approximately|about|exactly)\s+)?"
               r"(\d[\d,]*(?:\.\d+)?)\s*(\+|%)?\s*(million|billion|thousand)?\s*([a-z]+)?")
    return {(v.replace(",", ""), "%" if suffix == "%" else (scale or "") + ":" + (unit or "").rstrip("s"),
             "lower" if suffix == "+" or qualifier in {"over", "more than", "at least"} else
             "approximate" if qualifier in {"approximately", "about"} else "exact")
            for qualifier, v, suffix, scale, unit in re.findall(pattern, text.casefold())}


def validate_analysis(analysis: Analysis, description: str):
    if any(not contains(description, r.phrase) for r in analysis.requirements):
        raise ValueError("Analysis includes a requirement absent from the job description.")
    if any(not contains(description, k) for k in analysis.keywords):
        raise ValueError("Analysis includes a keyword absent from the job description.")


def _responsibility_text(text, posting):
    # A title-cased, posting-confirmed office named as the recipient of future
    # help is an organization reference. Keep every surrounding claim in scope.
    reference = re.compile(
        r"\b(?i:I (?:could|would|can) (?:help|support))\s+(?:[A-Z][\w.-]*\s+){0,4}"
        r"[A-Z][\w.-]*['’]s\s+(?P<name>(?:[A-Z][a-z]+\s+){1,5}(?:Division|Office|Department))\b")
    for match in reversed(list(reference.finditer(text))):
        if contains(posting, match['name']):
            start, end = match.span('name')
            text = text[:start] + ' ' + text[end:]
    return text


def _applicant_skill_text(text, job):
    """Keep the exact title of a prospective position out of applicant skill checks."""
    reference = (r"^(?P<prefix>\s*(?:for|i am applying for|i am interested in)\s+[^.!?\n]{0,110}?)"
                 + re.escape(job.title) + r"(?=\s+(?:position|role)\b)")
    return re.sub(reference,r"\g<prefix>",text,count=1,flags=re.I)


def omit_rejected_optional_claims(draft: Draft, report: Report):
    """Drop whole rejected claims without rewriting the rest of the draft."""
    failures = [issue for issue in report.issues if issue.severity == 'HARD_FAIL']
    if not failures or any(not issue.quote for issue in failures):
        return None
    rejected = {issue.quote for issue in failures}
    if draft.summary.text in rejected or any(claim.text in rejected for claim in (draft.letter[0],draft.letter[-1])):
        return None
    skills = [claim for claim in draft.skills if claim.text not in rejected]
    letter = [claim for claim in draft.letter if claim.text not in rejected]

    def keep_sections(sections):
        return [section.model_copy(update={'bullets':bullets}) for section in sections
                if (bullets := [claim for claim in section.bullets if claim.text not in rejected])]

    experience = keep_sections(draft.experience)
    projects = keep_sections(draft.projects)
    if not skills or len(letter)<3 or not (experience or projects):
        return None
    candidate = draft.model_copy(update={'skills':skills,'letter':letter,'experience':experience,'projects':projects})
    return candidate if candidate!=draft else None


def validate_draft(draft: Draft, profile: Profile, facts: list[Fact], *, job=None):
    issues = []
    fact_map = {f.id: f for f in facts}
    if any(f.applicant_id != profile.id for f in facts):
        return Report(outcome="HARD_FAIL", issues=[Issue(severity="HARD_FAIL", rule="OWNERSHIP", message="Evidence belongs to another applicant.")])

    def issue(severity, rule, message, quote=""):
        issues.append(Issue(severity=severity, rule=rule, message=message, quote=quote))

    def check(claim, employer=None, project=None, skill=False, letter=False):
        if any(fid not in fact_map for fid in claim.fact_ids):
            issue("HARD_FAIL", "CITATION", "Claim cites unknown or unselected evidence.", claim.text)
            return
        evidence = [fact_map[fid] for fid in claim.fact_ids]
        if any(f.status == "planned" for f in evidence):
            issue("HARD_FAIL", "PLANNED_EXPERIENCE", "Planned work cannot establish applicant experience.", claim.text)
        if any(f.status == "in_progress" for f in evidence) and not re.search(r"\b(?:in.progress|currently building|developing|working on|prototyping)\b", claim.text, re.I):
            issue("HARD_FAIL", "IN_PROGRESS_EXPERIENCE", "In-progress work must not be presented as completed.", claim.text)
        if employer and any(f.personal or f.employer.casefold() != employer.casefold() for f in evidence):
            issue("HARD_FAIL", "EMPLOYER", "Employment bullet cites another employer or personal project.", claim.text)
        if project and any(not f.personal or project not in {f.project, f.project.split(" / ", 1)[0]} for f in evidence):
            issue("HARD_FAIL", "PROJECT", "Personal project name or ownership does not match its evidence.", claim.text)
        from .attribution import attribution_issues
        issues.extend(attribution_issues(claim.text, evidence, facts, profile, metrics, employer=employer, personal_project=project))
        source = "\n".join(f.text for f in evidence)
        if letter and re.search(r'\b(?:will|would|could|can)\s+(?:\w+\s+){0,3}(?:reduce|increase|improve|save|cut|eliminate)\b[^.!?;]{0,100}\d',claim.text,re.I):
            issue('HARD_FAIL','FUTURE_RESULT','A past metric cannot establish a numeric future result for this employer.',claim.text)
        from .qualification import SKILLS, evidence_skills
        positive_support, ongoing_support = evidence_skills(evidence)
        if re.search(r"\b(?:in.progress|currently building|developing|working on|prototyping)\b", claim.text, re.I):
            positive_support = {**positive_support, **ongoing_support}
        skill_text = _applicant_skill_text(claim.text,job) if letter and job else claim.text
        for name, pattern in SKILLS.items():
            if re.search(pattern, skill_text, re.I) and name not in positive_support:
                issue("HARD_FAIL", "POSITIVE_SUPPORT", "Recognized technology/capability has no affirmative cited support: " + name, claim.text)
        if metrics(claim.text) - metrics(source):
            issue("HARD_FAIL", "METRIC", "Metric value, scale or unit is absent from cited evidence.", claim.text)
        for tool in TOOLS:
            if contains(skill_text, tool) and not contains(source, tool):
                issue("HARD_FAIL", "TECHNOLOGY", f"Unsupported technology: {tool}.", claim.text)
        scope = _responsibility_text(claim.text, job.description) if letter and job else claim.text
        for group in RESPONSIBILITIES:
            unsupported = [term for term in group if contains(scope, term)]
            if unsupported and not any(contains(source, term) for term in group):
                issue("HARD_FAIL", "RESPONSIBILITY", "Unsupported responsibility or credential: " + ', '.join(unsupported) + '.', claim.text)
        tool_text = claim.text
        if letter and job:
            # A verified employer name after "position with" identifies the
            # recipient, including recruiter references such as "Deploy's client".
            employer = r"\b(?:position|role|opportunity)\s+with\s+"+re.escape(job.company)+r"(?![\w-])"
            tool_text = re.sub(employer,' ',tool_text,flags=re.I)
        for match in re.finditer(r"\b(?:using|with|via)\s+([A-Z][A-Za-z0-9+#.]*)", tool_text):
            if not contains(source, match[1].rstrip(".")):
                issue("HARD_FAIL", "NAMED_TOOL", "Named tool is absent from cited evidence.", claim.text)
        if re.search(r"\b(?:team|staff|workforce)\s+(?:of\s+)?\d+", claim.text, re.I) and not re.search(r"\b(?:team|staff|workforce)\b", source, re.I):
            issue("HARD_FAIL", "SCOPE", "Customer or output counts cannot establish team size.", claim.text)
        # Reject named cross-employer attribution even in a cover-letter paragraph.
        for known in {f.employer for f in facts if not f.personal}:
            if contains(claim.text, known) and not any(f.employer == known for f in evidence):
                issue("HARD_FAIL", "EMPLOYER", "Named employer has no cited evidence.", claim.text)
        if skill and not contains(source, claim.text):
            issue("HARD_FAIL", "SKILL", "Skill must appear directly in its cited evidence.", claim.text)
        if re.search(r"\[[^]]+\]|```|\*\*|<[^>]+>", claim.text):
            issue("HARD_FAIL", "FORMAT", "Document contains markup or placeholders.", claim.text)
        if not contains(source, claim.text):
            issue("REVIEW", "PARAPHRASE", "Review the wording against the cited project evidence.", claim.text)

    check(draft.summary)
    for skill in draft.skills:
        check(skill, skill=True)
    employers = {r.employer.casefold() for r in profile.roles}
    if len({e.employer.casefold() for e in draft.experience}) != len(draft.experience):
        issue("HARD_FAIL", "STRUCTURE", "Duplicate employment sections.")
    for experience in draft.experience:
        if experience.employer.casefold() not in employers:
            issue("HARD_FAIL", "HISTORY", "Employment is absent from approved profile history.", experience.employer)
        for claim in experience.bullets:
            check(claim, employer=experience.employer)
    for project in draft.projects:
        for claim in project.bullets:
            check(claim, project=project.name)
    for paragraph in draft.letter:
        check(paragraph,letter=True)
    if not draft.experience and not draft.projects:
        issue("HARD_FAIL", "STRUCTURE", "Resume needs employment or personal project evidence.")
    resume_claims = [draft.summary, *draft.skills, *(c for e in draft.experience for c in e.bullets),
                     *(c for p in draft.projects for c in p.bullets)]
    count = sum(len(c.text.split()) for c in resume_claims) + sum(len(str(r.model_dump()).split()) for r in profile.roles) + 30
    bullets = sum(len(e.bullets) for e in draft.experience) + sum(len(p.bullets) for p in draft.projects)
    # A content budget is a guardrail, never evidence of actual pagination.
    # The approved design accommodates variable bullet counts across 3 projects.
    if count > (600 if draft.page_target == 1 else 800) or bullets > 20:
        issue("REVIEW", "SPACE_BUDGET", "Review a substantial resume for scan speed and actual rendered pagination; this broad signal is not a word target or reason to discard useful evidence.")
    if draft.page_target == 2:
        if len(draft.two_page_reason.split()) < 8:
            issue("REVIEW", "PAGE_JUSTIFICATION", "Two pages require a substantive justification and human layout review.")
        else:
            issue("REVIEW", "TWO_PAGES", "Confirm that the two-page justification warrants additional length.")
    if not 100 <= sum(len(c.text.split()) for c in draft.letter) <= 450:
        issue("REVIEW", "LETTER_LENGTH", "Review unusually sparse or long letters for substance, readability and actual one-page fit. Do not pad or cut meaningful evidence solely to reach a count.")
    outcome = "HARD_FAIL" if any(i.severity == "HARD_FAIL" for i in issues) else "REVIEW" if issues else "PASS"
    return Report(outcome=outcome, issues=issues)


def review_writing(draft: Draft, job, analysis: Analysis, *, brief=None, profile=None, facts=None):
    """Bounded style/relevance heuristics, separate from factual entailment.

    PASS means no listed heuristic fired, never that persuasion or accuracy was proven.
    Findings are always REVIEW and require no extra model call.
    """
    from difflib import SequenceMatcher
    issues = []

    def flag(rule, message, quote=""):
        issues.append(Issue(severity="REVIEW", rule="WRITING_" + rule, message=message, quote=quote))

    def tokens(text):
        return re.findall(r"[a-z0-9]+", text.casefold())

    bullets = [c.text for group in [*draft.experience, *draft.projects] for c in group.bullets]
    from collections import Counter
    leading=Counter(tokens(text)[0] for text in bullets if tokens(text))
    repeated=[verb for verb,count in leading.items() if count>=3 and count/max(1,len(bullets))>=.3]
    generic=sum(leading[v] for v in ['designed','developed','directed','created'])
    if repeated or (generic>=4 and generic/max(1,len(bullets))>=.4):
        flag("VERBS", "Repeated/generic bullet openings: "+', '.join(f'{v} ({n})' for v,n in leading.items() if n>1 or v in {'designed','developed','directed','created'})+
             ". Consider precise contribution verbs; preserve truthful architectural/AI-assisted direction rather than forcing synonyms.")
    if len(draft.summary.text.split()) > 45:
        flag("SUMMARY", "Consider a more compact summary focused on the role's supported engineering strengths.")
    if any(len(text.split()) > 40 for text in bullets):
        flag("SCAN", "Review long bullets for scan speed; preserve material qualifiers and exact metrics.")
    if len({tuple(tokens(text)) for text in bullets}) < len(bullets):
        flag("REDUNDANCY", "Resume repeats an accomplishment verbatim; retain distinct relevant contributions.")
    if not 3 <= len(draft.letter) <= 4:
        flag("STRUCTURE", "Use 3-4 purposeful body paragraphs: opportunity, evidence and professional close.")
    if draft.letter:
        opening = draft.letter[0].text
        company = re.sub(r",?\s+(?:inc\.?|llc|ltd\.?)$", "", job.company, flags=re.I)
        role_terms = set(tokens(job.title.split("(", 1)[0])) - {"i", "ii", "iii", "senior", "junior", "the", "and"}
        if not contains(opening, company) or not role_terms.intersection(tokens(opening)):
            flag("CONNECTION", "Opening should identify this employer/position and explain a credible connection.", opening)
        first=re.split(r'[.!?](?:\s+|$)',opening,maxsplit=1)[0]
        project_names={p.name for p in draft.projects}
        if re.match(r'In my personal\b',opening,re.I) or any(contains(first,n) for n in project_names):
            flag("PROJECT_OPENING", "Introduce professional background, role interest and value before niche personal project names.", opening)
        if profile and profile.roles and not any(contains(opening,r.title) or contains(opening,r.employer) for r in profile.roles):
            flag("BACKGROUND", "Opening should establish the applicant's actual professional background, without inventing an engineering title.", opening)
        if not re.search(r'\b(?:interests?|interested|appeals?|want|contribut\w*|opportunity|pursu\w*|bring|drawn)\b',opening,re.I):
            flag("INTEREST", "Explain credible interest in the posted responsibilities, not invented company enthusiasm.")
        if not re.search(r"\b(?:thank|thanks|appreciat\w*)\b", draft.letter[-1].text, re.I):
            flag("CLOSING", "Consider a concise appreciative closing without repeating the introduction.")
    letter = " ".join(c.text for c in draft.letter)
    # Narrow, explainable signals from observed weak prose, never a style score.
    for paragraph in draft.letter:
        if re.search(r"\b(?:provides? a (?:practical foundation|complementary example)|these are practical safeguards|this experience is (?:directly )?relevant to)\b", paragraph.text, re.I):
            flag("ABSTRACT_PROSE", "Review abstract relevance commentary: describe the supported work directly and let the example carry the connection where clear. This signal requires editorial judgment, not automatic rejection.", paragraph.text)
    sentences = [s.strip() for s in re.split(r"[.!?](?:\s+|$)", letter) if s.strip()]
    if len(sentences) >= 5 and sum(bool(re.match(r"I\b", s)) for s in sentences) / len(sentences) > .6:
        flag("VOICE", "Most sentences begin with I; consider more natural sentence structure without forced variation.")
    if re.search(r"\b(?:perfect fit|outstanding candidate|uniquely qualified|unparalleled expertise)\b", letter, re.I):
        flag("CLICHE", "Replace unsupported self-praise with a specific example.")
    if re.search(r"\b(?:was responsible for|were responsible for|tasked with)\b", " ".join(bullets), re.I):
        flag("ACTION", "Prefer a specific contribution and result over a passive responsibility description.")
    # Only flag substantial verbatim overlap; shared technologies and metrics are expected.
    if any(SequenceMatcher(None, tokens(b), tokens(p.text), autojunk=False).find_longest_match().size >= 18
           for b in bullets for p in draft.letter):
        flag("RESUME_REPEAT", "Letter repeats a long resume passage; explain the problem, judgment and relevance instead.")
    keywords = [k for k in analysis.keywords if k.strip()]
    resume = " ".join([draft.summary.text, *(c.text for c in draft.skills), *bullets])
    if keywords and not any(contains(resume, k) for k in keywords):
        flag("RELEVANCE", "No analyzed job keywords appear in the resume; review relevant approved evidence without inventing matches.")
    if brief:
        selected_names={p.name for p in draft.projects}
        for group in brief.get('personal_project_groups',[]):
            if group['presentation_overlap'] and len(selected_names.intersection(group['names']))>1:
                flag("PROJECT_OVERLAP", "Related entries selected: "+', '.join(group['names'])+
                     ". Verify their distinct scope earns separate space; normally retain the strongest entry. Never merge legacy/V2 claims.")
        resume_ids={fid for g in [*draft.experience,*draft.projects] for c in g.bullets for fid in c.fact_ids}
        omitted=[m for m in brief.get('verified_metric_candidates',[]) if m['fact_id'] in resume_ids and metrics(m['source_quote'])-metrics(resume)]
        if omitted:
            flag("METRICS", "Consider relevant approved scale rather than generic description; preserve exact units/qualifiers or document a relevance/readability reason for omission.",
                 ' | '.join(m['source_quote'] for m in omitted[:2]))
        supported=[row['keyword'] for row in brief.get('supported_technical_keywords',[])]
        missing=[k for k in supported if not contains(resume,k)]
        if len(supported)>=4 and len(missing)>len(supported)/2:
            flag("KEYWORD_COVERAGE", "Review supported job terminology omitted from this resume: "+', '.join(missing[:6])+". Include only genuinely useful, cited keywords.")
    return Report(outcome="REVIEW" if issues else "PASS", issues=issues)
