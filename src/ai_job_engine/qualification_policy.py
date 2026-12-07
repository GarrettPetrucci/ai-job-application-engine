"""Career, employment-location and posting-date gates for automatic selection."""
import re


VERSION = "engineering-qualification-v16"
FIT_LABELS = {'Confident': 'Strong', 'Target': 'Target', 'Reach': 'Reach', 'Super Reach': 'Super Reach'}
FIT_PRIORITY = {fit: rank for rank, fit in enumerate(FIT_LABELS)}


def fit_outcome(score):
    if score >= 80:
        return 'Confident'
    if score >= 50:
        return 'Target'
    if score >= 25:
        return 'Reach'
    return 'Super Reach'
US = {"us", "usa", "united states", "united states of america"}
FOREIGN = r"\b(?:london|india|united kingdom|uk|canada|germany|australia|brazil|emea|europe|poland|spain|ireland|singapore|bangalore|bengaluru|hyderabad|toronto|vancouver)\b"
ALIASES = {
    "atlanta": ("atlanta", "alpharetta", "decatur ga", "sandy springs"),
    "austin": ("austin", "round rock", "cedar park"),
    "boston": ("boston", "cambridge ma", "somerville ma", "waltham"),
    "chicago": ("chicago", "evanston", "schaumburg", "naperville"),
    "denver": ("denver", "boulder", "broomfield", "englewood co"),
    "los angeles": ("los angeles", "la ca", "santa monica", "culver city", "burbank"),
    "northern new jersey": ("northern new jersey", "north jersey", "newark", "parsippany", "summit", "jersey city", "hoboken", "hackensack", "paramus", "bergen county"),
    "northern virginia": ("northern virginia", "reston", "herndon", "mclean", "tysons", "fairfax", "ashburn", "alexandria", "vienna", "dulles"),
    "nyc": ("new york city", "new york", "nyc", "manhattan", "brooklyn"),
    "philadelphia": ("philadelphia", "king of prussia", "conshohocken", "bala cynwyd", "wayne pa", "malvern pa"),
    "san francisco": ("san francisco", "oakland", "south san francisco"),
    "seattle": ("seattle", "bellevue wa", "redmond", "kirkland"),
    "washington dc": ("washington dc", "washington d c", "district of columbia"),
}
REGION_WORDS = {
    "arlington": "va virginia northern", "atlanta": "ga georgia", "austin": "tx texas", "boston": "ma massachusetts",
    "chicago": "il illinois", "denver": "co colorado", "hoboken": "nj new jersey", "jersey city": "nj new jersey",
    "los angeles": "ca california", "northern new jersey": "nj new jersey northern north",
    "northern virginia": "va virginia northern", "nyc": "ny new york", "philadelphia": "pa pennsylvania metro",
    "san francisco": "ca california", "seattle": "wa washington", "washington dc": "dc d c district of columbia",
}


def match_category(value):
    """Display legacy outcomes without guessing a classification for old records."""
    if isinstance(value, dict):
        value = value.get('outcome')
    elif not isinstance(value, str):
        value = getattr(value, 'outcome', None)
    return {'Confident': 'Strong Match', 'Target': 'Growth Opportunity', 'Reach': 'Reach', 'Super Reach': 'Super Reach',
            'Strong Match': 'Strong Match', 'Growth Opportunity': 'Growth Opportunity'}.get(value, 'Unclassified')


def normalize(value):
    return " ".join(re.sub(r"[.,()]", " ", value.casefold()).split())


def preference_assessment(job, preferences):
    """Soft ranking only. Unknown hours/pay never become eligibility failures."""
    notes, penalty, compensation = [], 0, 0
    priority = preferences.workplace_priority
    workplace = priority.index(job.workplace) if job.workplace in priority else len(priority)
    if preferences.preferred_start_hour_eastern is not None:
        # Accept explicit wall-clock start/working-hours statements only. A
        # company's coast, HQ or source UTC eligibility offsets are not hours.
        times = []
        pattern = (r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*"
                   r"(ET|PT|CT|MT|Eastern(?: Time)?|Pacific(?: Time)?|Central(?: Time)?|Mountain(?: Time)?)\b")
        for line in job.description.splitlines():
            if not re.search(r"\b(?:start|working hours|work hours|core hours|schedule|workday)\b", line, re.I):
                continue
            if re.search(r"\b(?:before|after|between|flexible|preferred|optional|Arizona|Hawaii|UTC|GMT|PST|EST|CST|MST|EDT|PDT|CDT|MDT)\b|standard time|daylight time|start (?:at or )?by", line, re.I):
                continue
            for match in re.finditer(pattern, line, re.I):
                hour, minute = int(match[1]), int(match[2] or 0)
                if not 1 <= hour <= 12 or minute > 59:
                    continue
                zone = match[4].lower()
                offset = 3 if zone.startswith(('p',)) else 2 if zone.startswith(('m',)) else 1 if zone.startswith(('c',)) else 0
                eastern = ((hour % 12 + (12 if match[3].lower() == 'pm' else 0) + offset) * 60 + minute) % 1440
                times.append(eastern)
        if len(times) == 1:
            start = times[0]
            penalty = max(0, preferences.preferred_start_hour_eastern * 60 - start)
            notes.append(f"Stated start converts to {start // 60:02d}:{start % 60:02d} Eastern; scheduling is a preference only.")
        else:
            notes.append("Schedule requires review: required start in Eastern is unknown or ambiguous; opportunity retained.")
    if preferences.salary_ideal_min is not None:
        compensation = 1  # Unknown compensation stays neutral, never rejected.
        if not re.search(r"hour|daily|weekly|monthly|/hr", job.salary, re.I):
            amounts = [float(m[1].replace(',', '')) * (1000 if m[2] else 1)
                       for m in re.finditer(r"\$\s*(\d[\d,]*(?:\.\d+)?)\s*(k)?", job.salary, re.I)]
            if amounts:
                upper = max(amounts)
                compensation = 0 if upper >= preferences.salary_ideal_min else 1 if upper >= (preferences.salary_attractive_min or 0) else 2
                notes.append("Posted compensation considered for ranking only; it is not a desired-salary answer.")
    employment=0
    if preferences.employment_type_is_preference:
        contract=explicit_nonpermanent_employment(job)
        employment=0 if job.employment_type=='FullTime' and not contract else 2 if job.employment_type=='Unknown' and not contract else 1
        notes.append('Employment type: '+job.employment_type+('; posting describes a non-permanent arrangement' if contract else '')+'. Permanent full-time is strongly preferred; other or unconfirmed types do not block an otherwise qualified application.')
    elif preferences.full_time_only:
        employment = 0 if full_time_established(job) else 1
    return dict(preference_notes=notes, workplace_preference_rank=workplace,employment_preference_rank=employment,
                schedule_preference_penalty=penalty, compensation_preference_rank=compensation)


def explicit_part_time(job):
    # Employment status must describe this vacancy, not employees/customers the
    # full-time role supports. Unknown metadata itself remains permissible.
    part_time=r'part[\s\-\u2010-\u2015]?time'
    status_title=re.sub(r'\b(?:not|no)\s+(?:a )?'+part_time+r'\b','',job.title,flags=re.I)
    title_status=(re.search(r'^(?:'+part_time+r')\b',status_title,re.I)
        or re.search(r'(?:\(|\[|\s[-\u2010-\u2015]\s|:)\s*'+part_time+r'\s*(?:[,/)\]]|$)',status_title,re.I)
        or re.search(r'\b'+part_time+r'\s*$',status_title,re.I))
    # Positive, complete status constructions. Negated declarations and vague
    # mentions such as "experience managing part-time staff" do not match.
    status_patterns=[
        r'\bthis is (?:an? )?'+part_time+r' (?:role|position|job|opportunity)\b',
        r'\b(?:this|the|our) (?:role|position|job|opportunity) (?:is|will be|would be|is offered as|is offered on) (?:an? )?'+part_time+r'\b',
        r'(?m)^\s*(?:employment(?: type| status)?|job type|position type|work schedule|schedule)\s*:\s*'+part_time+r'\b',
        r'\bwe (?:are hiring|are seeking|are recruiting|seek) (?:an? )?'+part_time+r' (?:data |analytics |software |python |backend )?(?:engineer|developer|analyst)\b',
    ]
    return bool(title_status or any(re.search(p,job.description,re.I) for p in status_patterns))


def explicit_nonpermanent_employment(job):
    return bool(explicit_part_time(job)
        or re.search(r"\b(?:contract(?:.to.hire)?|c2h|freelance|temporary|internship|fixed.term)\b",job.title,re.I)
        or re.search(r'\bcontractor\s*(?:[)\]]|$)|^independent contractor\b',job.title,re.I)
        or re.search(r"\b(?:contract.to.hire|c2h|fixed.term|\d+.month contract|this (?:role|position) is (?:a )?(?:contract|temporary))\b",job.description,re.I)
        or re.search(r'\bthis is (?:an? )?(?:independent )?(?:contract|contractor) (?:role|position|job)\b',job.description,re.I)
        or re.search(r'\bDuration\s*:\s*\d+\s*[- ]?\s*(?:months?|weeks?)\b',job.description,re.I))


def employment_allowed(job, preferences):
    if preferences.employment_type_is_preference:
        return True
    nonpermanent = explicit_nonpermanent_employment(job)
    if preferences.full_time_only and (job.employment_type == 'Contract' or nonpermanent):
        # The saved full-time commitment policy permits an explicitly full-time
        # contract, but contract status alone does not establish its hours.
        if job.employment_type not in {'FullTime', 'Contract', 'Unknown'} or explicit_part_time(job):
            return False
        return bool(re.search(
            r'\b(?:this|the) (?:is (?:an? )?|(?:role|position|job) is (?:an? )?)full[- ]time\b|'
            r'(?m:^\s*(?:employment(?: type)?|job type|schedule)\s*:\s*full[- ]time\b)',
            job.description, re.I))
    return job.employment_type in {'FullTime', 'Unknown'} and not nonpermanent


def full_time_established(job):
    if explicit_part_time(job) or job.employment_type in {'PartTime', 'Internship', 'Temporary'}:
        return False
    if job.employment_type == 'FullTime' and not explicit_nonpermanent_employment(job):
        return True
    return bool(re.search(r'^(?:full[- ]time\b|[^\n]+\(full[- ]time\)\s*$)', job.title, re.I) or re.search(
        r'\b(?:(?:this|the|our) (?:full[- ]time (?:job|role|position)|'
        r'(?:role|position|job) (?:is|will be) (?:an? )?full[- ]time\b|'
        r'is (?:an? )?full[- ]time\b))|'
        r'(?m:^\s*(?:(?:employment(?: type)?|job type|schedule)\s*:\s*full[- ]time\b|'
        r'permanent full[- ]time employment[.\s]*$))', job.description, re.I))


def data_delivery_duties(evidence):
    """Grade the duties found by career_direction, without counting a skills list."""
    duties = ' '.join(evidence)
    signals = (
        r'\b(?:data pipelines?|ingestion|ETL|ELT|integrat\w* (?:external |partner )?(?:data|APIs?)|pipelines?[^.!?;]{0,65}\bdatasets?)\b',
        r'\b(?:data models?|dimensional model\w*|data transformation\w*|dbt|data warehouse\w*)\b',
        r'\b(?:data platform\w*|data infrastructure|data lake\w*|data quality|data workflows?)\b',
    )
    return sum(bool(re.search(pattern, duties, re.I)) for pattern in signals)


def clearly_unrelated_title(title):
    title = re.sub(r'[-_/]', ' ', title.casefold())
    engineering = re.search(r'\b(?:data|analytics|ai|ml|machine learning|platform|software|backend|back end|automation)\s+(?:engineer(?:ing)?|developer|architect)\b',title)
    if re.search(r'\b(?:recruiter|talent acquisition|recruiting coordinator|account executive|ai trainer|ai tutor|data annotator)\b', title):
        return True
    return not engineering and bool(re.search(r'\b(?:product manager|program manager|sales|customer success|technical writer|marketing|acquisition|demand generation|brand|partnerships?|business development|commercial|revenue operations|chief executive|chief financial|chief operating)\b',title))


def career_direction(title, preferences, description):
    """Require implementation duties; a technical title/skills list is insufficient."""
    title = re.sub(r"[-_/]", " ", title.casefold())
    if preferences.career_focus == "configured":
        # Do not impose the primary applicant's career move on another profile.
        direct = any(re.sub(r"[-_/]", " ", term.casefold()) in title for term in preferences.target_titles if term.strip())
        adjacent = any(re.sub(r"[-_/]", " ", term.casefold()) in title for term in preferences.adjacent_titles if term.strip())
        technical = re.search(r"\b(?:SQL|Python)\b", description, re.I) and re.search(r"\b(?:build|develop|design|automat|pipeline|ETL|data model|data quality|dashboard)", description, re.I)
        return ("Eligible", ["Matches this applicant's independently configured career direction."]) if direct or (adjacent and technical) else ("Excluded", ["Outside this applicant's configured role targets."])
    if clearly_unrelated_title(title):
        return "Excluded", ["Annotation/training or non-engineering career direction is outside this engineering transition."]
    targets = [*preferences.target_titles, *preferences.adjacent_titles]
    target = any(re.sub(r"[-_/]", " ", term.casefold()) in title for term in targets if term.strip())
    # Titles are retrieval hints. A specialist/analyst/architect title can still
    # describe implementation of the same data, AI or Python/backend systems.
    # Direct operation of data transformations/pipelines is engineering work.
    # Keep people management, dashboard use and a qualifications list separate.
    data_operation = re.compile(r'^(?:(?:manage|optimi[sz]e)\s+(?:data\s+(?:transformation|pipelines?|platforms?|infrastructure|warehouses?)|(?:modeled\s+)?metric\s+pipelines?)\b|integrate\s+data\s+from\b)', re.I)
    duties, in_requirements, explicit_duties, role_section = [], False, [], False
    for raw in description.splitlines():
        raw=re.sub(r'^\W+','',raw.strip()).replace('\u2019',"'")
        line = raw.strip().lstrip("-*• ")
        if re.search(r"^(?:(?:(?:required|minimum|basic|preferred)\s+)?(?:qualifications?|requirements?)|what you(?:['’]ll| will)? (?:bring|have|need)|what we (?:require|value|look for|want to see)|we['’]re looking for someone|about you|nice.to.have|preferred)\b", line, re.I):
            in_requirements = True
            role_section = False
        if re.match(r'^(?:(?:core|key|primary)\s+)?responsibilities\s*:?$',line,re.I):
            explicit_duties=[]
            in_requirements=False
            role_section=True
        if re.search(r"^(?:(?:(?:core|key|primary)\s+)?responsibilit|duties and responsibilit|what you(?:['’]ll| will) (?:do|build)|what we want you to do|the role|about the role|you will)", line, re.I):
            in_requirements = False
            role_section = True
        if len(line)<90 and re.match(r'^(?:benefits|compensation|about us|about our company|equal opportunity)\b',line,re.I):
            in_requirements=True
            role_section=False
        if re.fullmatch(r'about (?:the|this|your) (?:role|position|job)\s*:?',line,re.I):
            in_requirements=False;role_section=True
        if re.match(r"^(?:who you are|the right candidate|what(?:'s| is) required|you have\b|exceptional candidates will have\b|skills$|experience$|bonus$)",line,re.I):
            in_requirements=True;role_section=False
        if re.fullmatch(r'position expectations\s*:?\s*',line,re.I):
            explicit_duties=[];in_requirements=False;role_section=True
        if len(line)<100 and (re.match(r'^(?:what we offer|we take care of our people)\b',line,re.I) or re.match(r'^about\s+(?!(?:the|this|your) (?:role|position|job)\b|you\b)\S',line,re.I)):
            in_requirements=True;role_section=False
        if not in_requirements:
            duties.extend(re.split(r"(?<=[.!?;])\s+", line))
            if role_section:
                explicit_duties.extend(re.split(r"(?<=[.!?;])\s+", line))
    if explicit_duties:
        duties = explicit_duties
    else:
        duties=[line for line in duties if re.match(r'^(?:build|create|develop|design|implement|maintain|deploy|orchestrat|own|operat|scale)',line,re.I)
                or data_operation.search(line)
                or re.search(r"\byou(?:['’]ll| will| are responsible)",line,re.I)]
    # Verbs must describe construction/operation, not just using SQL for analysis.
    data_pipeline=(r'\bpipelines?\s+(?:(?:that|which)\s+|to\s+|for\s+)?'
                   r'ingest(?:s|ing)?\b[^.!?;\n]{0,65}\btransform(?:s|ing)?\b'
                   r'[^.!?;\n]{0,45}\b(?:data|datasets?)\b')
    objects = [r"(?:data |etl |elt |ingestion |streaming |modeled metric )pipelines?|datasets? (?:and|&) pipelines?|data ingestion|integrate data from|etl\b|elt\b|"+data_pipeline,
               r"data platform|data infrastructure|data warehouse|data lake|distributed (?:data |backend )?systems?",
               r"orchestrat|dbt|data transformations?|data ingestion(?:,? (?:and )?processing)?,? and transformation|dimensional model|data models?|data products?",
               r"\b(?:rag|llms?|generative ai|ai agents?|model serving|ml platform|machine learning (?:models?|infrastructure))\b",
               r"\b(?:backend|back.end|python services?|rest apis?|api services?)\b",
               r"(?:testing|tests?|monitoring).*(?:data[- ]quality|data transformations?|data models?)|data[- ]quality.*(?:tests?|testing|monitoring)",
               r"(?:python|sql).{0,45}(?:automation|workflow|infrastructure)|(?:automation|workflow).{0,45}(?:python|sql)",
               r"(?:production|mongodb|postgres(?:ql)?|mysql|distributed)\s+(?:database\s+)?(?:clusters?|databases?)|database (?:platform|operations|infrastructure)"]
    evidence, categories = [], set()
    for line in duties:
        if not re.search(r"\b(?:build(?:s|ing)?|built|creat(?:e|es|ed|ing)|develop(?:s|ed|ing)?|design(?:s|ed|ing)?|implement(?:s|ed|ing)?|maintain(?:s|ed|ing)?|deploy(?:s|ed|ing)?|orchestrat(?:e|es|ed|ing)|own(?:s|ed|ing)?|operat(?:e|es|ed|ing)|scal(?:e|es|ed|ing))\b", line, re.I) and not data_operation.search(line):
            continue
        if re.search(r"\b(?:not|never|no need to)\s+(?:build|create|develop|design|implement|maintain)", line, re.I):
            continue
        for index, pattern in enumerate(objects):
            if re.search(pattern, line, re.I):
                categories.add(index)
                evidence.append(line)
    evidence = list(dict.fromkeys(evidence))
    if re.search(r'\b(?:qa|quality assurance|test automation|software test)\b', title) and not data_delivery_duties(evidence):
        return 'Needs Review', ['The role emphasizes software testing; data delivery responsibilities are not established.']
    reporting = sum(bool(re.search(r"dashboard|business reporting|business insight|ad.hoc analy|kpi report", line, re.I)) for line in duties)
    if evidence and reporting > len(evidence):
        return "Needs Review", ["Description emphasizes reporting/dashboard work; engineering career direction needs review.", *evidence]
    if "analytics engineer" in title or "data analytics engineer" in title:
        production_models_and_tests = ({2, 5} <= categories and
            any(re.search(r'\bproduction data models?\b', line, re.I) for line in duties))
        if (len(categories & {0, 1, 2}) < 2 and not production_models_and_tests) or reporting > len(evidence):
            return "Needs Review", ["Analytics Engineering requires substantial pipeline/platform/transformation duties; scope is not established.", *evidence]
    if re.search(r"software engineer|full.stack|backend|back end|python", title) and not (categories & {3, 4}):
        return "Needs Review", ["Relevant Python/backend or AI implementation responsibilities require verification.", *evidence]
    if not evidence:
        if not re.search(r"\b(?:engineer|developer|architect)\b", title):
            return "Excluded", ["Description does not establish relevant data, AI or Python/backend implementation responsibilities."]
        return "Needs Review", ["Engineering responsibilities are not established by the description; title and qualifications alone are insufficient."]
    configured = " ".join(targets).casefold()
    configured_categories = set()
    if re.search(r"data|etl|elt|analytics|warehouse", configured):
        configured_categories.update({0, 1, 2})
    if re.search(r"\bai\b|llm|machine learning|\bml\b|genai", configured):
        configured_categories.add(3)
    if re.search(r"python|backend|back.end|software", configured):
        configured_categories.update({4, 6, 7})
    if not target and not (categories & configured_categories):
        return "Excluded", ["Engineering duties do not support this applicant's data/AI/backend transition."]
    return "Eligible", evidence


def location_rank(job, preferences, applicant_location=""):
    """Evaluate actual location alternatives; never borrow a country across them."""
    details = job.location_details or [{"location": x, "country": ""} for x in (job.locations or [job.location])]
    valid = [1] if job.workplace == 'Remote' and job.remote_scope == 'Worldwide' and preferences.include_us_remote else []
    unknown = False
    if job.workplace == 'Remote' and job.timezone_restrictions and not set(job.timezone_restrictions) & {-4,-5}:
        return 99, "Remote timezone eligibility requires applicant-location verification."
    for option in details:
        location = normalize(option.get("location", ""))
        country = option.get("country", "").casefold()
        if not country and len(details) == 1 and len(job.countries) == 1:
            country = job.countries[0].casefold()
        us = country in US or bool(re.search(r"\b(?:united states|usa|u s|us)\b", location))
        # Split a combined ATS field into alternatives. A named US city is
        # affirmative local availability even when other alternatives are foreign.
        alternatives = re.split(r"\s*[;|/]\s*|\s+or\s+", location)
        for place in alternatives:
            place = re.sub(r"^" + re.escape(normalize(job.company)) + r"\s+(?:hq|office)\s*", "", place)
            if (country and country not in US) or re.search(FOREIGN, place):
                continue
            local_remote = job.workplace == "Remote" or bool(re.search(r"\bremote\b", place))
            for index, group in enumerate(preferences.location_priorities, 1):
                for city in group:
                    city_key = city.casefold()
                    if city_key == "arlington" and not re.search(r"\b(?:va|virginia)\b", place):
                        continue
                    if city_key == "nyc" and re.search(r"new york state|upstate|albany|buffalo", place):
                        continue
                    for alias in ALIASES.get(city_key, (normalize(city),)):
                        if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", place):
                            # A matching city name cannot override an incompatible
                            # country/state suffix (Hoboken, Belgium; Vienna,
                            # Austria; Philadelphia, MS). Keep ambiguous labels out.
                            remainder = re.sub(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", " ", place)
                            words = set(re.findall(r"[a-z]+", remainder))
                            allowed = set((REGION_WORDS.get(city_key, "") + " us usa united states of america office hq hybrid onsite on site remote greater area metro metropolitan").split())
                            if words - allowed:
                                continue
                            if not local_remote:
                                valid.append(index)
                            elif not applicant_location or not any(a in normalize(applicant_location) for a in ALIASES.get(city_key, (normalize(city),))):
                                unknown = True  # Remote in one state/city is not nationwide.
                            else:
                                valid.append(index)
            if local_remote and preferences.include_us_remote:
                country_scope = re.fullmatch(r"(?:remote\s*[-:,]?\s*)?(?:us|usa|united states|united states of america)(?:\s*[-:,]?\s*remote)?", place)
                if us and (country_scope or place == "remote"):
                    valid.append(1)
                elif not place or "remote" in place:
                    unknown = True
    if valid and job.workplace == "Remote":
        # Geographic restrictions need affirmative residence compatibility.
        restrictions = [line for line in job.description.splitlines() if not re.search(r'fair chance|conviction|arrest|privacy notice|equal (?:employment|opportunity)',line,re.I) and re.search(
            r"(?:must|need to|required to) (?:be (?:based|located)|reside|live)|(?:this|the) (?:role|position|job) (?:is|will be) (?:based|located) in|(?:only|exclud(?:e|ing)|eligible|approved|following) (?:in )?(?:states|locations)|(?:hir\w*|employ\w*) only in|remote.{0,35}(?:except|excluding)|cannot (?:hir|employ)", line, re.I)]
        if restrictions:
            return 99, "Remote residence restrictions require applicant-location verification: " + restrictions[0][:350]
    if valid:
        return min(valid), None
    if unknown or not job.location.strip():
        return 99, "Employment from the applicant's location is not specified or not supplied; verify US remote eligibility."
    return 99, "Location is outside this applicant's approved US search areas."


def preparation_location_rank(job, preferences, applicant_location=''):
    rank, issue = location_rank(job, preferences, applicant_location)
    if issue or preferences.career_focus != 'engineering_transition':
        return rank
    if job.workplace == 'Remote':
        for index, group in enumerate(preferences.location_priorities, 1):
            if any(normalize(place) == 'los angeles' for place in group):
                return index - .5
        return len(preferences.location_priorities) + .5
    return rank


def posting_freshness(job, current, preferences):
    original = job.original_posted_at if job.original_posting_evidence else None
    # Backward compatible source snapshots with explicit first-publication provenance.
    if original is None and job.publication_basis == "First published":
        original = job.published_at
    supplied = original or job.published_at
    age_seconds = None if not supplied or not supplied.tzinfo else (current - supplied).total_seconds()
    age = None if age_seconds is None or age_seconds < 0 else int(age_seconds // 86400)
    if age_seconds is not None and age_seconds > min(preferences.stale_days, 30) * 86400:
        return age, "Older posting", None
    if original is None or age is None:
        return age, "Original date unverified", None
    return age, "Recent" if age_seconds <= preferences.recent_days * 86400 else "Within 30 days", None
