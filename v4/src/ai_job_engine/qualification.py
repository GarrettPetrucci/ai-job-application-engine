"""Explainable qualification against approved evidence, not inferred credentials.

Scores are rule-based evidence coverage, not hiring probabilities. Unresolved
eligibility and missing metadata remain visible; source dates are never invented.
"""
from datetime import datetime, timezone
import re

from .models import DiscoveredJob, Fact, Profile, Qualification, RequirementAssessment, SearchPreferences


SKILLS = {
    "SQL": r"\bSQL\b", "Python": r"\bPython\b", "SQL Server": r"\b(?:SQL Server|MSSQL)\b",
    "Teradata": r"\bTeradata\b", "Power BI": r"\bPower\s?BI\b", "Tableau": r"\bTableau\b",
    "Alteryx": r"\bAlteryx\b", "Excel": r"\bExcel\b(?!\s+at\b)", "Power Automate": r"\bPower Automate\b",
    "AWS": r"\b(?:AWS|Amazon Web Services)\b", "Azure": r"\b(?:Azure|Microsoft Azure)\b",
    "GCP": r"\b(?:GCP|Google Cloud(?: Platform)?)\b", "Spark": r"\b(?:Spark|PySpark|Apache Spark)\b",
    "Snowflake": r"\bSnowflake\b", "dbt": r"\bdbt\b", "BigQuery": r"\bBigQuery\b",
    "Looker": r"\b(?:Looker|LookML)\b", "Fivetran": r"\bFivetran\b", "Hex": r"\bHex\b",
    "Segment": r"\bSegment\b", "CRM": r"\b(?:CRM|Salesforce)\b",
    "Redshift": r"\bRedshift\b", "Databricks": r"\bDatabricks\b", "Airflow": r"\bAirflow\b",
    "Kafka": r"\bKafka\b", "Airbyte": r"\bAirbyte\b", "Docker": r"\bDocker\b",
    "Kubernetes": r"\bKubernetes\b", "Terraform": r"\bTerraform\b", "Linux": r"\bLinux\b",
    "Git": r"\b(?:Git|GitHub|GitLab|version control)\b", "Java": r"\bJava\b", "Scala": r"\bScala\b",
    "JavaScript": r"\b(?:JavaScript|Node\.?js|TypeScript)\b", "Go": r"\b(?:Golang|Go programming)\b",
    "C++": r"(?<!\w)C\+\+(?!\w)", "Rust": r"\bRust\b", "React": r"\bReact\b",
    "PostgreSQL": r"\b(?:PostgreSQL|Postgres)\b", "MongoDB": r"\bMongoDB\b",
    "pandas": r"\bpandas\b", "Polars": r"\bPolars\b", "NumPy": r"\bNumPy\b", "PyTorch": r"\bPyTorch\b",
    "TensorFlow": r"\bTensorFlow\b", "scikit-learn": r"\bscikit[- ]learn\b",
    "LLMs": r"\b(?:LLMs?|large language models?|Ollama|Qwen(?:2[.]5)?)\b", "RAG": r"\b(?:RAG|retrieval augmented generation|retrieval-augmented generation)\b",
    "Embeddings": r"\bembeddings?\b", "Vector databases": r"\b(?:vector databases?|vector stores?|Pinecone|Weaviate)\b",
    "LangChain": r"\bLangChain\b", "LLM evaluation": r"\b(?:LLM evaluations?|evals|evaluating (?:AI|LLM|agents))\b",
    "Data pipelines": r"\b(?:pipelines?|data ingestion|data transformation|ETL|ELT)\b",
    "Data modeling": r"\b(?:data model(?:ing|ling|s)?|dimensional model(?:ing|ling)?|star schema)\b",
    "Data quality": r"\b(?:data quality|data validation|QC checks|quality checks)\b",
    "APIs": r"\b(?:APIs?|REST|RESTful)\b", "Automation": r"\bautomat(?:ion|ed|ing|e)\b",
    "API development": r"\b(?:(?:build(?:ing)?|design(?:ing)?|develop(?:ing)?|implement(?:ing)?)\s+(?:[\w-]+\s+){0,3}(?:APIs?|endpoints)|API servers?|API development)\b",
    "SQLite": r"\bSQLite\b", "Orchestration": r"\b(?:orchestrat\w*|dependency sequencing)\b",
    "Scheduling": r"\b(?:scheduling|scheduled operations|missed.run catch.up)\b",
    "Stakeholder communication": r"\b(?:stakeholder|business-facing|requirements translation)\b",
    "Business intelligence": r"\b(?:business intelligence|BI (?:tools?|platforms?)|data visuali[sz]ation|dashboards?)\b",
    "Cloud platforms": r"\b(?:cloud (?:platforms?|infrastructure|data warehouses?)|cloud-native)\b",
    "Backend development": r"\b(?:backend (?:systems?|development|engineering)|back-end development|full.stack development)\b",
    "Frontend development": r"\b(?:frontend|front-end) (?:development|expertise|engineering)\b",
    "Machine learning": r"\b(?:machine learning (?:models?|basics|fundamentals)|ML techniques|model training)\b",
    "Accounting": r"\b(?:accounting principles|double.entry|reconciliation.{0,25}settlement)\b",
    "Experimentation": r"\b(?:A/B test|experimentation|experimental design|causal inference)\b",
    "Predictive modeling": r"\b(?:scoring algorithms?|classification models?|risk.adjustment models?|predictive model(?:ing|s)?)\b",
    "SAS": r"\bSAS\b", "R": r"\bR (?:programming|language)\b",
    "dlt": r"\bdlt\b", "PostHog": r"\bPostHog\b", "Modal": r"\bModal\b",
    "People management": r"\b(?:manag(?:e|ing|ed) (?:a |the )?team|people management|direct reports|hiring engineers)\b",
    "Distributed systems": r"\bdistributed (?:production )?systems?\b",
    "MLOps": r"\bMLOps\b", "CI/CD": r"\bCI\s*/\s*CD\b|continuous (?:integration|delivery|deployment)",
    "Software testing": r"\b(?:unit tests?|integration tests?|software testing|test automation)\b",
    "Feature stores": r"\bfeature stores?\b", "Model monitoring": r"\b(?:model (?:monitoring|drift|degradation)|data drift)\b",
}
TECHNOLOGIES = set(SKILLS) - {"Data pipelines", "Data modeling", "Data quality", "Automation", "Stakeholder communication", "People management", "Business intelligence", "Accounting"}
ALTERNATIVES = ({"AWS", "Azure", "GCP"}, {"Python", "Java", "Scala", "JavaScript", "Go", "Rust", "C++"},
                {"Snowflake", "BigQuery", "Redshift", "Databricks"}, {"Power BI", "Tableau"})
from .qualification_policy import (FIT_PRIORITY, fit_outcome, VERSION, career_direction, location_rank, posting_freshness,
    preference_assessment, employment_allowed, full_time_established)

_NUMBER_WORDS = ('zero','one','two','three','four','five','six','seven','eight','nine','ten')
_EXPERIENCE_NUMBER = re.compile(r'\b(' + '|'.join(_NUMBER_WORDS) + r')(?:\s*\((\d+)\)|(?=\s+(?:years|yrs)\b))', re.I)
_EXPERIENCE_YEARS = r'\b(\d+)(?:\s*(?:[-–]|to)\s*\d+)?\+?\s*(?:years|yrs)\b'
_MINIMUM_TENURE = re.compile(r'\b(?:needs?|requires?|minimum(?: of)?|at least)\s+' + _EXPERIENCE_YEARS + r'\s+(?:of\s+)?(?:[\w/-]+\s+){0,4}experience\b', re.I)


def _numeric_tenure(text):
    return _EXPERIENCE_NUMBER.sub(lambda match: match[2] or str(_NUMBER_WORDS.index(match[1].casefold())),text)


def relevant_title(title: str, preferences: SearchPreferences, description=""):
    # Unknown engineering scope is retained for review, never auto-selected.
    return career_direction(title, preferences, description)[0] != "Excluded"


def requirement_lines(description, *, exact_quotes=False):
    """Keep source quotations and distinguish required from preferred sections."""
    result = []
    section = None
    lines = [part for raw in description.splitlines() for part in re.split(r"(?<=[.!?;])\s+(?=[A-Z])", raw)]
    for raw in lines:
        line = raw.replace("\u200b", "").strip().strip("-*\u2022 ")
        if not line:
            continue
        heading=re.sub(r'^\W+','',line).replace('\u2019',"'")
        if re.fullmatch(r'about (?:the|this|your) (?:role|position|job)\s*:?',heading,re.I):
            section=None
            continue
        if re.fullmatch(r'(?:exceptional candidates will have|bonus(?: points if you have)?)(?:\s*:|[.]{0,3})',heading,re.I):
            section='preferred'
            continue
        if re.fullmatch(r'(?:you have|who you are|(?:mandatory )?skills|experience)(?:\s*:|[.]{0,3})',heading,re.I) or re.match(r'^the right candidate for this role',heading,re.I):
            section='required'
            continue
        if re.fullmatch(r'(?:security )?clearance\s*:?$', heading, re.I):
            section = 'required'
            continue
        if re.match(r'^(?:final offer amounts|actual compensation|the (?:base )?salary range)',line,re.I):
            section=None
            continue
        # "Not required" and "like to see" headings introduce preferences, even
        # though they contain words that would otherwise mark a required section.
        if len(line) < 100 and re.search(r"\bnot (?:strictly )?required\b|(?:we(?:['\u2019]d| would) (?:like|love) to see)|would be (?:nice|great|a plus)\s*:?$", heading, re.I):
            section = 'preferred'
            continue
        short = len(line) < 100 and not line.endswith(".") and not re.search(r"\b(?:degree|bachelor|master|GPA|years|yrs)\b", line, re.I) and not any(re.search(pattern, line, re.I) for pattern in SKILLS.values())
        if short and re.fullmatch(r"(?:(?:strongly|highly)\s+)?(?:nice.to.haves?|preferred(?:[\s/&-]+(?:knowledge|skills|experience|qualifications|requirements|abilities|ksa|and))*|bonus(?: points)?|desired(?: skills|experience|qualifications)?|a plus|what sets you apart)\s*:?", line, re.I):
            section = "preferred"
            continue
        if short and re.search(r"qualification|requirements|required|competencies|must have|skills.{0,15}experience|experience.{0,15}skills|what you(?:['’]ll| will)? (?:bring|need|have)|you have|what we (?:require|value|look for)|we['’]re looking for someone|what skills and experiences|you may be a (?:good )?fit|about you|who you are|what we(?:['’]re| are) looking", line, re.I):
            section = "required"
            continue
        if short and re.search(r"salary|benefits|compensation|perks|why join|what do we like|what (?:you|we)(?:['’]ll| will) (?:do|work)|you will|responsibilit|about (?:us|the role)|our (?:team|mission)|what we offer|the process|equal opportunity|application guidelines|life at|operating principles", line, re.I):
            section = None
            continue
        # Future duties describe work to do, not experience already required.
        if section is None and re.match(r"^you(?:'ll| will)\s+(?:build|create|develop|design|implement|maintain|own|evaluate)\b", heading, re.I) and not re.search(r'\b(?:must|required)\b',line,re.I):
            continue
        explicit = re.search(r"\b(?:must have|required|proficien\w*|experience with|experience in|expertise in|knowledge of|fluent in|hands.on)\b", line, re.I)
        if section or explicit or _MINIMUM_TENURE.search(_numeric_tenure(line)):
            optional = [match for match in re.finditer(r'\(([^()]*)\)', line)
                        if re.search(r'\b(?:preferred|nice.to.have|a (?:strong )?plus|bonus)\b', match[1], re.I)]
            if section == 'required' and optional:
                result.extend((match[1], 'preferred') for match in optional)
                if exact_quotes:
                    # Writer analysis must quote the posting verbatim. Keep the
                    # explicit preference in the source wording as well.
                    result.append((line,'required'))
                    continue
                main = line
                for match in optional:
                    main = main.replace(match[0], '')
                line = ' '.join(main.split()).replace(' .', '.')
            priority = "preferred" if re.search(r"\bpreferred\b|nice.to.have|a (?:strong )?plus|bonus", line, re.I) else (section or "required")
            if len(line) >= 10:
                result.append((line, priority))
    return list(dict.fromkeys(result))[:40]


def evidence_skills(facts: list[Fact]):
    support, ongoing = {}, {}
    for fact in facts:
        if fact.status == "planned":
            continue
        for skill, pattern in SKILLS.items():
            affirmed = False
            for line in (fact.project + "\n" + fact.text).splitlines():
                match = re.search(pattern, line, re.I)
                if not match:
                    continue
                before = line[max(0, match.start() - 70):match.start()]
                if re.search(r"\b(?:no|not|never|planned|planning|future|learn(?:ing)?)\b", before, re.I):
                    continue
                affirmed = True
                break
            if affirmed:
                target = support if fact.status == "completed" else ongoing
                target.setdefault(skill, []).append(fact.id)
    for category, names in (("Business intelligence", ("Power BI", "Tableau")), ("Cloud platforms", ("AWS", "Azure", "GCP"))):
        for target in (support, ongoing):
            ids = {fid for name in names for fid in target.get(name, [])}
            if ids:
                target[category] = sorted(set(target.get(category, [])) | ids)
    return support, ongoing


def career_years(profile, current):
    """General employment tenure only, with overlapping role dates merged."""
    months = {name.casefold(): index for index, name in enumerate(
        ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
    intervals = []
    for role in profile.roles:
        dates = re.findall(r"\b([A-Za-z]{3,9})\s+(\d{4})\b", role.dates)
        if not dates:
            continue
        first = dates[0]
        start = int(first[1]) * 12 + months.get(first[0][:3].casefold(), 1)
        if re.search(r"present|current", role.dates, re.I):
            end = current.year * 12 + current.month
        elif len(dates) > 1:
            end = int(dates[-1][1]) * 12 + months.get(dates[-1][0][:3].casefold(), 1)
        else:
            continue
        if end >= start:
            intervals.append((start, end))
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return sum(end - start for start, end in merged) / 12


def education_supported(quote, profile):
    """Degree level and field, never presence of just any education record."""
    if re.search(r"(?:or |/ ?)(?:equivalent|comparable) (?:work |professional )?experience", quote, re.I):
        return True  # The posting explicitly permits a non-degree route.
    levels = []
    if re.search(r"bachelor|undergraduate|\bB\.?S\.?\b|\bB\.?A\.?\b", quote, re.I):
        levels.append("bachelor")
    if re.search(r"master|\bM\.?S\.?\b|\bM\.?A\.?\b", quote, re.I):
        levels.append("master")
    if re.search(r"ph\.?d|doctor", quote, re.I):
        levels.append("doctor")
    for record in profile.education:
        degree = record.degree.casefold()
        level = "doctor" if re.search(r"ph\.?d|doctor", degree) else "master" if "master" in degree else "bachelor" if re.search(r"bachelor|\bb\.?s\.?\b|\bb\.?a\.?\b", degree) else None
        if levels and level not in levels:
            continue
        fields = re.findall(r"\b(?:data science|data analytics|computer science|engineering|mathematics|statistics|finance|accounting|economics|nursing|law|business|quantitative)\b", quote, re.I)
        direct = any(field.casefold() in degree for field in fields)
        related = bool(re.search(r"related|quantitative|similar", quote, re.I)) and bool(re.search(r"data science|data analytics|computer science|math|statistic|engineering|quantitative", " ".join(fields), re.I)) and bool(re.search(r"data science|data analytics|computer science|math|statistic|engineering", degree))
        if fields and not (direct or related):
            continue
        gpa = re.search(r"(\d\.\d+)(?:\s*[-–]\s*\d\.\d+)?\s*(?:or (?:above|higher)|minimum)?\s*GPA|GPA.{0,20}?(\d\.\d+)", quote, re.I)
        if gpa:
            try:
                if not record.gpa or float(record.gpa) < float(gpa[1] or gpa[2]):
                    continue
            except ValueError:
                continue
        return True
    return False


def _dataframe_alternatives(quote):
    """Contiguous OR lists only; AND, tenure and separate clauses break groups."""
    spans=sorted((m.start(),m.end(),name) for name in ('SQL','pandas','Polars')
                 for m in re.finditer(SKILLS[name],quote,re.I))
    groups=[];chain=[];has_or=False
    connector=(r'\s*(?:,\s*)?(?:or|/)\s*'
               r'(?:(?:(?:a|an|the)\s+)?data\s*frames?\s+librar(?:y|ies)\s*(?:like|such as|including)?\s*[:(]?\s*)?')
    for start,end,name in spans:
        between=quote[chain[-1][1]:start] if chain else ''
        connected=bool(chain) and (re.fullmatch(connector,between,re.I) or re.fullmatch(r'\s*,\s*',between))
        if not connected:
            if has_or and len({s[2] for s in chain})>1:groups.append(chain)
            chain=[];has_or=False
        elif re.search(r'\bor\b|/',between,re.I):has_or=True
        chain.append((start,end,name))
    if has_or and len({s[2] for s in chain})>1:groups.append(chain)
    return groups


def assess_line(quote, supported):
    """Count alternatives as requirement units, retaining literal missing tools."""
    terms = {skill for skill, pattern in SKILLS.items() if re.search(pattern, quote, re.I)}
    if re.search(r'\b(?:sales|marketing|recruit(?:ing|ment)?|talent|candidate|student.to.founder|lead.generation|customer.acquisition)\s+pipelines?\b',quote,re.I) and not re.search(r'\b(?:data|ETL|ELT|ingestion|streaming)\s+pipelines?\b',quote,re.I):
        terms.discard('Data pipelines')
    if "API development" in terms:
        terms.discard("APIs")  # Consuming a public API does not prove building it.
    matched = terms & supported.keys()
    missing = terms - supported.keys()
    groups, notes, units, consumed = [], [], [], set()
    minimum = re.search(r"(?:at least|minimum of)\s+(\d+)\s+(?:of (?:the following|these)|(?:of )?(?:these )?tools)", quote, re.I)
    if not minimum:
        choice_groups=_dataframe_alternatives(quote)
        grouped_starts={start for group in choice_groups for start,_,_ in group}
        for group in choice_groups:
            choices={name for _,_,name in group}
            supplied=choices & supported.keys()
            groups.append(sorted(choices))
            units.append(('one of '+"/".join(sorted(choices)),bool(supplied),True))
            # A repeated skill outside the OR clause remains independently required.
            grouped_only={name for name in choices if all(m.start() in grouped_starts for m in re.finditer(SKILLS[name],quote,re.I))}
            consumed |= grouped_only
            if supplied:missing -= grouped_only
    if minimum:
        choices = terms & TECHNOLOGIES
        if choices:
            need = int(minimum[1])
            have = min(need, len(choices & matched))
            units += [(f"tool choice {index + 1}: " + "/".join(sorted(choices)), index < have, True) for index in range(need)]
            consumed |= choices
            groups.append(sorted(choices))
            if have == need:
                missing -= choices
    if not minimum and re.search(r"\bcloud (?:platform|infrastructure|data warehouse)", quote, re.I) and re.search(r"such as|e\.g\.|like |or similar", quote, re.I):
        cloud_products = {"AWS", "Azure", "GCP", "Snowflake", "BigQuery", "Redshift", "Databricks", "Cloud platforms"}
        choices = (terms & cloud_products) - consumed
        if choices:
            met = "Cloud platforms" in supported
            if re.search(r"cloud data warehouses?", quote, re.I):
                met = bool(set(supported) & {"Snowflake", "BigQuery", "Redshift", "Databricks"})
            units.append(("Cloud platforms", met, True))
            consumed |= choices
            groups.append(sorted(choices))
            if met:
                missing -= choices
                matched.add("Cloud platforms")
                notes.append("Cloud-platform capability is supported; listed example products are not each claimed as experience.")
    flexible = bool(re.search(r"\bor\b|such as|e\.g\.|like |ours (?:are|is)|for example|comparable", quote, re.I))
    families = [*ALTERNATIVES, {"Power BI", "Tableau", "Looker", "Hex"}, {"dbt", "Alteryx"}]
    for family in families:
        choices = (terms & family) - consumed
        if not choices or not flexible:
            continue
        alternatives_allowed = len(choices) >= 2 and bool(re.search(r"\bor\b", quote, re.I))
        explicit_equivalent = bool(re.search(r"or (?:a |another )?(?:similar|comparable|equivalent)|or another general.purpose|ours (?:are|is)", quote, re.I))
        supplied = (set(supported) & family) if explicit_equivalent else (matched & choices)
        # An employer's named BI stack is contextual when the requirement itself
        # asks for BI tools. Other documented BI tools satisfy that capability.
        if re.search(r"BI (?:tools?|platforms?)|business intelligence|visualization", quote, re.I) and re.search(r"ours|e\.g\.|such as|like |or similar", quote, re.I) and family == {"Power BI", "Tableau", "Looker", "Hex"}:
            supplied = set(supported) & family
            alternatives_allowed = True
        if not (alternatives_allowed or explicit_equivalent):
            continue
        group = choices | supplied
        groups.append(sorted(group))
        unit = "one of " + "/".join(sorted(group))
        units.append((unit, bool(supplied), True))
        consumed |= choices
        if supplied:
            missing -= choices
            matched |= supplied
            if supplied - terms:
                notes.append("Explicit equivalent-tool option supported by " + ", ".join(sorted(supplied - terms)) + "; named tools are not claimed as experience.")
    for term in terms - consumed:
        units.append((term, term in matched, term in TECHNOLOGIES))
    return matched, missing, groups, notes, units


def _approved_eligibility(answers,applicant_id,meaning):
    """Reuse only explicit global factual approvals; ambiguity never creates a fact."""
    values={answer.response.strip().casefold() for answer in answers
            if answer.applicant_id==applicant_id and answer.meaning==meaning
            and answer.status=='APPROVED' and answer.auto_reuse and not answer.scope_application_id}
    if len(values)!=1:return None
    response=next(iter(values))
    return True if response=='yes' else False if response=='no' else None




def clearance_requirement(quote):
    """Distinguish holding clearance now from a later employer-sponsored step."""
    if not re.search(r'\bclearance\b',quote,re.I):return None
    if re.search(r'\bclearance\b.{0,20}\b(?:is not|not) required\b|\bno (?:active |current |existing |security )*clearance (?:is )?(?:required|needed)\b',quote,re.I):return None
    active=(re.fullmatch(r'(?:an? )?(?:active|current|existing)\b.{0,45}\bclearance[. ]*',quote,re.I)
        or re.search(r'\b(?:active|current|existing)\b.{0,45}\bclearance\b.{0,65}\b(?:required|must|necessary)\b',quote,re.I)
        or re.search(r'\b(?:requires?|must|shall|need to)\b.{0,35}\b(?:hold|possess|have|maintain)\b.{0,55}\bclearance\b',quote,re.I)
        or re.search(r'\brequires?\b.{0,30}\b(?:active|current|existing)\b.{0,40}\bclearance\b',quote,re.I))
    future=re.search(r'\b(?:obtain|obtainable|sponsor(?:ship|ed)?|after (?:hire|hiring|employment)|following (?:hire|employment))\b',quote,re.I)
    if active and not (future and (future.start()<active.start() or re.search(r'\b(?:do not|not required|no active)\b',quote,re.I))):return 'active'
    if future:return 'later'
    if re.search(r'\bclearance\b.{0,25}\b(?:required|necessary)\b|\brequires?\b.{0,30}\bclearance\b',quote,re.I):return 'uncertain'
    return None


def evaluate(job: DiscoveredJob, profile: Profile, facts: list[Fact], preferences: SearchPreferences,
             *, clock=lambda: datetime.now(timezone.utc),eligibility_answers=(), skill_support=None) -> Qualification:
    if any(f.applicant_id != profile.id for f in facts):
        raise ValueError("Qualification evidence belongs to another applicant.")
    eligibility_answers=tuple(eligibility_answers)
    current = clock()
    age, freshness, freshness_issue = posting_freshness(job, current, preferences)
    if job.description_quality != 'full':
        reason = 'Complete job description is unavailable. Employer details are needed before assessing qualifications and location.'
        return Qualification(outcome='Needs Review', score=None, reasons=[reason], unverified=[reason],
                             eligibility_issues=[reason], age_days=age, freshness=freshness)
    career_status, career_evidence = career_direction(job.title, preferences, job.description)
    rank, location_issue = location_rank(job, preferences, profile.location)
    geography_status = "Eligible" if not location_issue else "Needs Review" if "not specified" in location_issue or "verification" in location_issue else "Excluded"
    gates = dict(career_status=career_status, career_evidence=career_evidence, geography_status=geography_status,
                 **preference_assessment(job, preferences))
    reasons, unverified = [], []
    if job.source=='nyc' and job.provenance.get('residency_review'):
        unverified.append(job.provenance['residency_review'])
    if not job.fetched_at.tzinfo or not 0 <= (current - job.fetched_at).total_seconds() <= 7 * 86400:
        reasons.append("Saved source observation is older or undated; verify the official application is live before preparation.")
    if freshness=='Original date unverified':
        reasons.append('Original posting date is unknown; no date is inferred. Official listing availability is checked before live preparation.')
    elif freshness=='Older posting':
        reasons.append('Posting age is a ranking preference; an older posting may proceed if its official form remains live.')
    hard_rejection = None
    if career_status == "Excluded":
        hard_rejection = career_evidence[0]
    elif career_status == "Needs Review":
        unverified.append(career_evidence[0])
    if not employment_allowed(job, preferences):
        hard_rejection = ("Employment is not established as full-time." if preferences.full_time_only else
                          "Employment is contract, temporary, part-time or otherwise outside permanent full-time preferences.")
    elif not preferences.employment_type_is_preference and job.employment_type == "Unknown":
        reasons.append("Employment type is not supplied; unknown is not part-time. Do not claim a commitment the posting does not establish.")
    if job.workplace == "Unknown" and set(preferences.workplaces) != {"Remote", "Hybrid", "OnSite"}:
        unverified.append("Work arrangement is unknown.")
    elif job.workplace != "Unknown" and job.workplace not in preferences.workplaces:
        hard_rejection = "Work arrangement is outside the applicant's preferences."
    if location_issue:
        if geography_status == "Needs Review":
            unverified.append(location_issue)
        else:
            hard_rejection = location_issue
    if freshness_issue:
        unverified.append(freshness_issue)
        reasons.append(freshness_issue)
    if job.expires_at and job.expires_at <= current:
        hard_rejection = "The source listing has expired."
    gates.update(eligibility_status="Excluded" if hard_rejection else "Needs Review" if unverified else "Eligible",
                 eligibility_issues=[hard_rejection] if hard_rejection else list(unverified))
    if hard_rejection:
        return Qualification(outcome="Rejected", score=0, reasons=[hard_rejection, *reasons],
                             unverified=unverified, location_priority=rank, age_days=age, freshness=freshness, **gates)
    supported, ongoing = skill_support if skill_support is not None else evidence_skills(facts)
    supported = dict(supported)
    assessments, missing_required, matched_all, missing_all = [], set(), set(), set()
    required_units, preferred_units, stretch = {}, {}, []
    confirmed = set(profile.confirmed_skill_gaps)
    for skill in confirmed & supported.keys():
        supported.pop(skill)
        stretch.append("Conflicting evidence was not credited for: " + skill)
    used_transfer = False
    hard_missing = set()
    long_tenure = []
    advanced_degree = False
    tenure_limit = career_years(profile, current) + 1
    for quote, priority in requirement_lines(job.description):
        matched, missing, alternatives, transferable, units = assess_line(quote, supported)
        terms = matched | missing
        if priority == "required":
            used_transfer = used_transfer or bool(transferable)
            missing_required |= missing
            # Products named only as examples are not individually mandatory.
            core = re.sub(r'\([^()]*\b(?:such as|e\.g\.)[^()]*\)|\b(?:such as|e\.g\.|for example)[^.;()]*', ' ', quote, flags=re.I)
            hard_missing |= {term for term in missing if term not in SKILLS or re.search(SKILLS[term], core, re.I)}
            for key, met, _ in units:
                required_units.setdefault(key, float(met))
            if not terms and re.search(r"experience|skilled|proficien|expertise|knowledge|familiar|ability to", quote, re.I) and re.search(
                    r"systems?|infrastructure|engineering|architect|production|scale|platform|models?|databases?|cloud|deploy|programming|security|industry|banking|fintech", quote, re.I):
                stretch.append("Evidence for a stated qualification is incomplete: " + quote)
                required_units["Scope: " + quote] = 0
            if re.search(r"\b(?:bachelors?|masters?|ph\.?d|degree|GPA)\b", quote, re.I):
                met = education_supported(quote, profile)
                required_units["Education: " + quote] = float(met)
                if not met:
                    stretch.append("Requested education level, field, or GPA is not established by approved profile metadata.")
                    if re.search(r"\b(?:masters\b|master['\u2019]s|master of|ph\.?d\b|doctorate)", quote, re.I):
                        advanced_degree = True
            required_license=re.search(r'\b(?:active|current|valid|professional)\b.{0,30}\blicen[cs]e\b|\b(?:must|requires?|required)\b.{0,25}\b(?:hold|possess|have)\b.{0,35}\blicen[cs]e\b|\blicen[cs]e\b.{0,20}\b(?:required|mandatory)\b|\blicensure\b.{0,25}\b(?:required|mandatory)\b',quote,re.I)
            if required_license:
                unverified.append("Required professional license needs approved evidence review: " + quote)
            clearance=clearance_requirement(quote)
            if clearance in {'active','uncertain'}:
                unverified.append('Active clearance is required or its timing is unresolved; no clearance is claimed: '+quote)
            elif clearance=='later':
                reasons.append('Clearance is an obtain/later/sponsorship requirement, not a claim of currently holding clearance: '+quote)
            if re.search(r"\b(?:citizenship|citizens?)\b",quote,re.I):
                us_scope=bool(re.search(r'\bUS\b|\bU[.]S[.]?(?!\w)|\bUnited States\b|\bAmerican\b',quote,re.I))
                if not us_scope or _approved_eligibility(eligibility_answers,profile.id,'citizenship_us') is not True:
                    unverified.append('Required citizenship is not established by an explicit matching approved answer: '+quote)
                else:reasons.append('U.S. citizenship requirement supported by the approved reusable Answer Bank fact.')
            if re.search(r'\b(?:work authori[sz]ation|authorized to work|right to work)\b',quote,re.I):
                foreign_scope=bool(re.search(r'\b(?:Canada|Canadian|UK|United Kingdom|EU|Europe|Australia)\b',quote,re.I))
                if foreign_scope or _approved_eligibility(eligibility_answers,profile.id,'work_authorization_us') is not True:
                    unverified.append('Required work authorization is not established by an explicit matching approved answer: '+quote)
                else:reasons.append('U.S. work authorization supported by the approved reusable Answer Bank fact.')
            if re.search(r'without (?:visa )?sponsorship|(?:cannot|unable to|will not) sponsor|sponsorship (?:is )?(?:not available|unavailable)',quote,re.I):
                if _approved_eligibility(eligibility_answers,profile.id,'visa_sponsorship_us') is not False:
                    unverified.append('Employer cannot sponsor; an explicit approved sponsorship answer is required.')
                else:reasons.append('No-sponsorship requirement supported by the approved reusable Answer Bank fact.')
            years = re.search(_EXPERIENCE_YEARS, _numeric_tenure(quote), re.I)
            if years and int(years[1]):
                # Dates establish general career history, never tenure with a
                # particular tool or professional production AI experience.
                general_analytics = bool(re.search(r"\b(?:analytics|data analy(?:sis|tical)|analytical|quantitative analysis|similar (?:technical )?role)\b", quote, re.I))
                tenure_scope = quote.split(",", 1)[0]
                tool_specific = any(re.search(SKILLS[term], tenure_scope, re.I) for term in TECHNOLOGIES)
                supported_years = career_years(profile, current) if general_analytics and not tool_specific else 0
                requested_years = int(years[1])
                # Use the lowest route a line offers; skip years that only
                # stand in for a degree the applicant already has.
                lowest = min(int(found[1]) for found in re.finditer(_EXPERIENCE_YEARS, _numeric_tenure(quote), re.I) if found[1])
                replaces_degree = re.search(r'\bor equivalent\s*\(\s*(?:minimum\s*(?:of\s*)?)?\d', _numeric_tenure(quote), re.I) and education_supported(quote, profile)
                if lowest > tenure_limit and not replaces_degree:
                    long_tenure.append(f'{lowest}+ years')
                required_units["Tenure: " + quote] = min(1, supported_years / requested_years)
                if supported_years >= requested_years:
                    reasons.append("Approved role dates support the general analytics tenure requirement.")
                else:
                    stretch.append(("General analytics tenure is shorter than requested: " if supported_years else
                                    "Role-specific years requirement is not independently established: ") + years[0])
                upper = re.search(r"\b(\d+)\s*[-\u2013]\s*(\d+)\s*(?:years|yrs)\b", quote, re.I)
                if upper and re.search(r"recent graduates|upcoming|designed for|maximum|no more than", quote, re.I) and career_years(profile, current) > int(upper[2]):
                    required_units["Early-career scope: " + quote] = 0
                    stretch.append("Approved role dates exceed the posting's requested early-career range.")
            for skill in matched:
                if re.search(r"\bprofessional experience\b|\bindustry experience\b|\bproduction (?:use cases|experience|systems)\b", quote, re.I) and all(f.personal for f in facts if f.id in supported[skill]):
                    required_units["Professional scope: " + skill] = .5
                    stretch.append("Only personal-project evidence supports a professional/production requirement: " + skill)
        else:
            for key, met, _ in units:
                preferred_units.setdefault(key, float(met))
            if not terms and re.search(r"\b(?:industry|banking|fintech|sector)\b", quote, re.I):
                preferred_units["Industry scope: " + quote] = 0
        unknown = missing - confirmed
        if priority == "required" and unknown:
            stretch.append("Required experience not yet verified in the Career Bank: " + ", ".join(sorted(unknown)))
        if missing & ongoing.keys():
            stretch.append("Some requested skills have only in-progress evidence: " + ", ".join(sorted(missing & ongoing.keys())))
        matched_all |= matched
        missing_all |= missing
        ids = sorted({fid for skill in matched for fid in supported[skill]})
        assessments.append(RequirementAssessment(quote=quote, priority=priority, matched=sorted(matched), missing=sorted(missing), fact_ids=ids,
                                                 alternatives=alternatives, transferable=transferable, unknown=sorted(unknown), confirmed_gaps=sorted(missing & confirmed)))
    # Optional skills never cancel a required gap elsewhere.
    missing_all = (missing_all - matched_all) | missing_required
    preferred_units = {key: credit for key, credit in preferred_units.items() if key not in required_units}
    weight = 4 * len(required_units) + len(preferred_units)
    score = round(100 * (4 * sum(required_units.values()) + sum(preferred_units.values())) / weight) if weight else 0
    if not weight:
        reasons.append("The posting has no scorable qualification requirements. Review the duties and evidence directly.")
    # An unmet hard requirement makes the role a reach at best. It is never
    # rejected for this: the applicant decides. Preferences do not count here.
    hard_gaps = sorted(hard_missing) + list(dict.fromkeys(long_tenure)) + (['advanced degree'] if advanced_degree else [])
    if hard_gaps:
        score = min(score, 49)
        reasons.append('Hard requirements not met: ' + ', '.join(hard_gaps))
    if unverified:
        outcome = "Needs Review"
        gates.update(eligibility_status="Needs Review", eligibility_issues=list(dict.fromkeys(unverified)))
        reasons.append("Eligibility requires verification before preparation.")
    else:
        outcome = fit_outcome(score)
    if matched_all:
        reasons.append("Documented matches: " + ", ".join(sorted(matched_all)))
    if missing_required:
        reasons.append("Required skills not documented: " + ", ".join(sorted(missing_required)))
    reasons.extend(stretch)
    if used_transfer:
        reasons.append("An explicit equivalent-tool option uses transferable evidence; named missing products are not claimed as experience.")
    if any(f.personal and f.id in {fid for a in assessments for fid in a.fact_ids} for f in facts):
        reasons.append("Some support is from personal projects, not professional employment.")
    reasons.append("Salary is informational and did not affect eligibility. Assessment covers recognized requirements, not every prose assertion.")
    return Qualification(outcome=outcome, score=score, reasons=reasons, requirements=assessments,
                         matched_skills=sorted(matched_all), missing_skills=sorted(missing_all),
                         unknown_skills=sorted(missing_all - confirmed), confirmed_gaps=sorted(missing_all & confirmed),
                         unverified=list(dict.fromkeys(unverified)), location_priority=rank, age_days=age, freshness=freshness, **gates)


def automatically_eligible(result, stale_days=30):
    return (result.version == VERSION and result.career_status == "Eligible" and result.geography_status == "Eligible"
            and result.eligibility_status == 'Eligible'
            and not result.unverified and result.outcome in FIT_PRIORITY)


DIRECT_ENGINEERING_TITLES = re.compile(
    r'\b(?:(?:data(?: analytics| platform| infrastructure| integration| warehouse)?|big data|analytics|business intelligence|bi|'
    r'applied ai|ai|machine learning|ml(?: platform)?|mlops|python) (?:engineer|architect|developer)|'
    r'(?:etl|elt|sql) (?:developer|engineer)|(?:engineer(?: [ivx0-9]+)?[, ]+data))\b', re.I)


def document_preparation_hold(job, result, preferences):
    """V3 admits by reliable job identity, career direction and confirmed incompatibility."""
    from .manual_opportunity import preparation_destination
    from .posting_review import UNAVAILABLE, posting_verification
    from .qualification_policy import clearly_unrelated_title

    if posting_verification(job, {}) == UNAVAILABLE or (job.expires_at and job.expires_at <= datetime.now(timezone.utc)):
        return 'Posting closed or expired'
    if not preparation_destination(job):
        return 'Reliable posting or job alert required'
    direct = (preferences.career_focus == 'engineering_transition'
              and DIRECT_ENGINEERING_TITLES.search(re.sub(r'[-_/]', ' ', job.title)))
    if clearly_unrelated_title(job.title) or not (direct or career_direction(job.title, preferences, job.description)[0] == 'Eligible'):
        return 'Outside the applicant’s saved career direction'
    if not employment_allowed(job, preferences):
        return 'Confirmed employment type is outside the applicant’s preferences'
    if job.workplace != 'Unknown' and job.workplace not in preferences.workplaces:
        return 'Confirmed work arrangement is outside the applicant’s preferences'
    if job.workplace != 'Unknown':
        _, location_issue = location_rank(job, preferences)
        if location_issue and 'outside' in location_issue:
            return location_issue
    return ''


def preparation_hold_reason(job, result, preferences):
    from .posting_review import MANUAL_VERIFIED, UNAVAILABLE, VERIFIED, posting_verification
    verification = posting_verification(job, {})
    if verification == UNAVAILABLE:
        return UNAVAILABLE
    if job.description_quality != 'full':
        return 'Complete job description needed'
    if not automatically_eligible(result):
        if result.version != VERSION:
            return 'Saved qualification uses an older qualification policy'
        return next(iter(result.eligibility_issues), 'Career, location or mandatory eligibility needs review')
    if preferences.full_time_only and (not employment_allowed(job, preferences) or not full_time_established(job)):
        return 'Full-time status unverified or outside policy'
    if verification not in {VERIFIED, MANUAL_VERIFIED}:
        return 'Official employer application destination unverified'
    return ''


def select_batch(candidates, maximum=None, *, recent_days=7, stale_days=30, prescreened=False):
    """Order by fit tier first, with no category quota."""
    if maximum is not None and (not isinstance(maximum, int) or isinstance(maximum, bool) or maximum < 1):
        raise ValueError("Qualified scheduling batch size must be a positive integer.")
    unique = {}
    for job_id, result in candidates:
        if not prescreened and not automatically_eligible(result, stale_days):
            continue
        unique.setdefault(job_id, result)

    def order(pair):
        job_id, result = pair
        age_bucket = 1 if result.age_days is None else 0 if result.age_days < recent_days else 2 if result.age_days > stale_days else 1
        score = result.score if result.outcome != 'Rejected' else None
        fit = (FIT_PRIORITY[fit_outcome(score)] if score is not None else 4) if prescreened else FIT_PRIORITY[result.outcome]
        return (fit, result.employment_preference_rank, -(score or 0), age_bucket, result.location_priority, result.compensation_preference_rank, result.schedule_preference_penalty,
                result.workplace_preference_rank, job_id)

    ranked = sorted(unique.items(), key=order)
    return [key for key, _ in (ranked if maximum is None else ranked[:maximum])]
