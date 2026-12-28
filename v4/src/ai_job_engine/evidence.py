"""Human-approved Career Bank imports and deterministic project retrieval.

Adapted from inspected V1 career_bank.py: explicit ownership, section parsing,
exclusion of goals/current-state text, and preservation of project context.
No provider or document-writing path calls the import function.
"""
import ast
import json
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

from .config import Workspace
from .database import Database, digest
from .models import Analysis, Fact, Profile, Role


def words(text):
    return set(re.findall(r"[a-z][a-z0-9+#.]*", text.casefold())) - {
        "the", "and", "with", "for", "from", "that", "this", "will", "our", "your", "you", "are", "have", "job", "role"}


def parse_bank(text: str, profile: Profile, revision_id: str):
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    if not re.match(r"(?:#\s*)?" + re.escape(profile.name) + r"(?=\s*(?:—|–|-|$))", first, re.I):
        raise ValueError("Career bank owner does not match the applicant profile.")
    projects = []
    current = None
    employer = ""
    section = "Evidence"
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if line.startswith("# "):
            employer = re.split(r"\s+[—–-]\s+", line[2:], maxsplit=1)[0]
            continue
        if line.startswith("## "):
            title = line[3:].strip()
            pieces = re.split(r"\s+[—–-]\s+", title, maxsplit=1)
            project_employer, title = pieces if len(pieces) == 2 else (employer, title)
            current = {"employer": project_employer, "project": title, "line": number, "lines": []}
            if "high-level project index" in title.casefold():
                current = None
            elif not project_employer:
                raise ValueError("Each project must identify its employer or Personal Projects context.")
            else:
                projects.append(current)
            section = "Evidence"
            continue
        if line.startswith("### ") or (line.startswith("**") and line.endswith("**")):
            section = line.strip("#* ")
            continue
        if current is None or not line or re.match(r"^(goal|current state|problem|business problem)\b", section, re.I):
            continue
        # Keep section labels, qualifiers, technologies and outcomes together.
        value = re.sub(r"^[-*•]\s+", "", line).replace("**", "")
        current["lines"].append(section + ": " + value)
    facts = []
    for project in projects:
        if not project["lines"]:
            continue
        content = "\n".join(project["lines"])
        fact_id = "fact_" + digest(profile.id + "\n" + project["employer"] + "\n" + project["project"] + "\n" + content)[:24]
        status_text = " ".join(line for line in project["lines"] if line.casefold().startswith("status:"))
        status = "planned" if re.search(r"\bplanned\b", status_text, re.I) else "in_progress" if re.search(r"in.progress|ongoing", status_text, re.I) else "completed"
        facts.append(Fact(id=fact_id, applicant_id=profile.id, revision_id=revision_id,
                          employer=project["employer"], project=project["project"], section="Project evidence",
                          text=content, source_line=project["line"], personal="personal" in project["employer"].casefold(), status=status))
    if not facts or len({f.id for f in facts}) != len(facts):
        raise ValueError("Career bank has no usable projects or contains duplicate projects.")
    return facts


def import_bank(workspace: Workspace, db: Database, profile: Profile, source: Path, approved_by: str, *, evidence_only=False):
    if not approved_by.strip():
        raise ValueError("A human approver is required for an evidence import.")
    db.check_profile_identity(profile)
    raw = Path(source).read_bytes()
    sha = digest(raw)
    revision_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:evidence:" + profile.id + ":" + sha))
    facts = parse_bank(raw.decode("utf-8-sig"), profile, revision_id)
    folder = workspace.path("evidence", profile.id)
    folder.mkdir(exist_ok=True)
    snapshot = folder / (sha + ".md")
    # Content-addressed: an identical import never creates a second bank copy.
    if snapshot.exists() and snapshot.read_bytes() != raw:
        raise ValueError("Existing evidence snapshot was modified; restore it before importing.")
    if not snapshot.exists():
        with snapshot.open("xb") as stream:
            stream.write(raw)
    db.import_revision(profile, revision_id, sha, str(snapshot.relative_to(workspace.root)),
                       approved_by.strip(), str(Path(source).resolve()), facts, evidence_only=evidence_only)
    # Profile is a human-editable import template. The database owns the accepted snapshot.
    if not evidence_only:
        workspace.path("profiles", profile.id + ".json").write_text(profile.model_dump_json(indent=2), encoding="utf-8")
    return revision_id


def load_facts(workspace: Workspace, db: Database, applicant_id, revision_id=None):
    row = db.evidence_revision(applicant_id, revision_id) if revision_id else db.active_evidence(applicant_id)
    snapshot = workspace.path(row["relative_path"])
    if digest(snapshot.read_bytes()) != row["sha256"]:
        raise ValueError("Approved Career Bank changed. Import a reviewed revision; do not edit snapshots.")
    profile = db.profile(applicant_id)
    expected = parse_bank(snapshot.read_text(encoding="utf-8-sig"), profile, row["id"])
    facts = [Fact.model_validate(f) for f in json.loads(row["facts_json"])]
    if facts != expected or any(f.applicant_id != applicant_id or f.revision_id != row["id"] for f in facts):
        raise ValueError("Evidence ownership or source integrity failed.")
    return row["id"], facts


def retrieve(facts: list[Fact], analysis: Analysis, description: str, limit=6, *, role_title=''):
    """Rank approved support for actual JD capabilities, without project rotation.

    Audit paths and verification prose must not outrank the accomplishment.
    Retrieval supplies evidence; the writer still selects the final cited claims.
    """
    from .qualification import SKILLS, evidence_skills
    demanded = {name for name, pattern in SKILLS.items() if re.search(pattern, description, re.I)}
    if role_title:
        if re.search(r'\b(?:ai|ml|mlops|machine learning)\b',role_title,re.I):
            demanded.update(('Python','LLMs','LLM evaluation','APIs','Software testing'))
        elif re.search(r'\b(?:python|backend|software)\b',role_title,re.I):
            demanded.update(('Python','APIs','SQLite','Software testing'))
        else:
            demanded.update(('SQL','Python','Data pipelines','Data modeling','Data quality'))
    required = {name for name, pattern in SKILLS.items()
                if any(r.priority == "required" and re.search(pattern, r.phrase, re.I) for r in analysis.requirements)}
    engineering = bool(demanded & {"Data pipelines", "LLMs", "Orchestration", "Backend development", "API development"})
    engineering_skills = {"Data pipelines", "Data modeling", "Data quality", "Orchestration", "Scheduling",
                          "LLMs", "APIs", "API development", "Backend development", "SQLite", "Software testing"}
    reporting_skills = {"Business intelligence", "Power BI", "Tableau", "Excel", "Stakeholder communication"}
    ai_focus=bool(demanded & {"LLMs","LLM evaluation","RAG","Embeddings","Vector databases","MLOps"})
    backend_focus=bool(demanded & {"Backend development","API development"})
    focus_skills=({"Python","LLMs","LLM evaluation","RAG","Embeddings","Vector databases","APIs","Software testing"}
                  if ai_focus else {"Python","Backend development","API development","PostgreSQL","SQLite","APIs","Software testing"}
                  if backend_focus else {"SQL","Python","SQL Server","Teradata","Data pipelines","Data quality","Data modeling","Orchestration"})
    transferable={"SQLite","Backend development","API development","Software testing","Orchestration","Scheduling"}
    query = words(" ".join(analysis.keywords) + " " + description + " " + role_title)

    def substance(fact):
        return [line for line in fact.text.splitlines()
                if not re.match(r"(?:Supporting evidence|Verification(?: and limitations)?|Verified (?:scope|scale and scope|experience)|Status|Context(?: and ownership)?|Ownership)\s*:", line, re.I)]

    def score(fact):
        # Paths, caveats and ownership notes are context, not positive skills.
        lines=substance(fact)
        supported = evidence_skills([fact.model_copy(update={'text':'\n'.join(lines)})])[0]
        capability = 0
        for skill in demanded & supported.keys():
            weight = 4 if engineering and skill in focus_skills else 3 if engineering and skill in engineering_skills else 0.5 if engineering and skill in reporting_skills else 1
            capability += weight * (2 if skill in required else 1)
        if engineering:
            # Transferable engineering support helps retrieval, never qualification scores.
            capability += 1.5 * len((supported.keys() & transferable) - demanded)
        content = words(fact.project + " " + " ".join(lines))
        lexical = len(query & content) / max(1, len(content)) ** 0.5
        score=capability * 10 + lexical
        if engineering and re.search(r'\b(?:dashboard|visuali[sz]ation|Tableau|Power BI)\b',fact.project,re.I):
            score *= .45
        return score

    candidates = [(score(f), f) for f in facts if f.status != "planned"]
    candidates.sort(key=lambda pair: (-pair[0], pair[1].id))
    ranked=[fact for relevance,fact in candidates if relevance>0]
    if limit<4:return ranked[:limit]
    # Preserve relevant employment proof even when a large personal bank has
    # many overlapping entries. This changes writing retrieval, not eligibility.
    professional=[fact for fact in ranked if not fact.personal][:2]
    selected=list(professional);families=set()
    # Keep direct reporting operations evidence in mixed engineering/BI briefs
    # when a required line explicitly calls for that product and scope.
    for product, pattern in (('Tableau', r'\b(?:Server/Cloud|publishing|permissions|dashboard operations)\b'),
                             ('Power BI', r'\b(?:administr\w+|permissions|workspace operations)\b')):
        if any(r.priority == 'required' and re.search(SKILLS[product], r.phrase, re.I)
               and re.search(pattern, r.phrase, re.I) for r in analysis.requirements):
            matching = next((f for f in ranked if not f.personal and re.search(SKILLS[product], f.project, re.I)
                             and re.search(r'\b(?:operations|administration)\b', f.project, re.I)), None)
            if matching and matching not in selected:
                selected.append(matching)
    for fact in ranked:
        if fact in selected:continue
        if len(selected)>=limit:break
        if fact.personal:
            family=project_identity(fact.project)
            if family not in families and len(families)>=2:continue
            families.add(family)
        selected.append(fact)
    return selected


def project_identity(project):
    """Presentation similarity only; never evidence that projects are identical."""
    family=project.split(' / ',1)[0]
    stop={'ai','v1','v2','v3','data','platform','workflow','automation','engine','system','personal','project','and'}
    return tuple(sorted(words(family)-stop)) or (family.casefold(),)


def build_writing_brief(job, profile, analysis, facts, employer_context=None):
    """Deterministic evidence map and narrative plan, not a qualification decision.

    Quotes are source data, recommended wording is constrained to cited capabilities,
    and absent evidence is unknown. No additional hosted request is made.
    """
    from .qualification import SKILLS, evidence_skills
    if any(f.applicant_id!=profile.id for f in facts) or len({f.revision_id for f in facts})>1 or len({f.id for f in facts})!=len(facts):
        raise ValueError('Writing brief evidence must have one applicant, one revision and unique fact IDs.')
    facts=[f for f in facts if f.status!='planned']
    support,ongoing=evidence_skills(facts)
    lookup={f.id:f for f in facts}
    related={'Airflow':['Orchestration','Scheduling'], 'Snowflake':['SQL','SQLite','Data modeling'],
             'AWS':['Python','SQL'], 'Azure':['Python','SQL'], 'GCP':['Python','SQL'],
             'Spark':['Python','Data pipelines'], 'API development':['APIs'],
             'RAG':['LLMs','Data pipelines'], 'Machine learning':['LLMs'], 'MLOps':['Software testing','LLMs']}
    def excerpts(ids, skills):
        result=[]
        for fid in ids[:2]:
            fact=lookup[fid]
            lines=[l for l in fact.text.splitlines() if l.lower().startswith(('what i built:','what i built','impact:','scale:'))]
            matching=[line for line in lines if any(re.search(SKILLS[s],line,re.I) for s in skills)]
            result.append({'fact_id':fid,'project':fact.project,'source_quote':next(iter(matching or lines),fact.text)[:240]})
        return result
    mapping=[]
    for requirement in analysis.requirements:
        capabilities=[]
        for skill,pattern in SKILLS.items():
            if not re.search(pattern,requirement.phrase,re.I):continue
            exact=support.get(skill,[])
            transferable=list(dict.fromkeys(fid for other in related.get(skill,[]) for fid in support.get(other,[]))) if not exact else []
            status='exact' if exact else 'confirmed_gap' if skill.casefold() in {g.casefold() for g in profile.confirmed_skill_gaps} else 'related' if transferable else 'unknown'
            ids=exact or transferable
            capabilities.append({'keyword':skill,'match':status,'fact_ids':ids[:4], 'support':excerpts(ids,[skill] if exact else related.get(skill,[])),
                'recommended_wording':('Describe '+skill+' only within the cited scope.' if exact else
                    'Describe the cited actual capability as transferable; do not claim '+skill+'.' if transferable else
                    'Do not claim '+skill+'; not established in selected approved evidence.')})
        mapping.append({'job_requirement':requirement.phrase,'priority':requirement.priority,'capabilities':capabilities,
            'scope':'Exact labels refer to individual affirmed capabilities, not proof of the entire requirement.',
            'manual_review':bool(not capabilities or re.search(r'\byears?|mentoring|leadership|production AI|fine.tun',requirement.phrase,re.I))})
    demanded={skill for skill,pattern in SKILLS.items() if re.search(pattern,job.description,re.I)}
    professional=[f for f in facts if not f.personal]
    personal=[f for f in facts if f.personal]
    metric_candidates=[]
    for f in professional:
        for line in f.text.splitlines():
            if line.lower().startswith(('scale:', 'impact:')) and re.search(r'\d',line):
                metric_candidates.append({'fact_id':f.id,'source_quote':line,'priority':'high if relevant; never invent or change units'})
    def relevance(f):
        skills=evidence_skills([f])[0]
        return len(demanded & skills.keys()) + 2*min(2,sum(m['fact_id']==f.id for m in metric_candidates))
    professional=sorted(professional,key=lambda f:-relevance(f))
    groups={}
    for f in personal:groups.setdefault(project_identity(f.project),[]).append(f)
    project_groups=[]
    for group in groups.values():
        names=list(dict.fromkeys(f.project.split(' / ',1)[0] for f in group))
        scope=[l for f in group for l in f.text.splitlines() if re.search(r'context.*ownership|distinct from|legacy',l,re.I)]
        project_groups.append({'names':names,'fact_ids':[f.id for f in group], 'presentation_overlap':len(names)>1,
            'verified_scope_notes':scope[:4], 'recommendation':'Normally select one entry from related presentation groups; retain two only for material verified complementary scope. Never merge citations across project names.'})
    def strengths(group):
        available=evidence_skills(group)[0]
        return [s for s in SKILLS if s in demanded and s in available][:5]
    current=profile.roles[0].title if profile.roles else 'Professional'
    strengths_text=', '.join(strengths(professional)) or 'the approved professional accomplishments'
    personal_text=', '.join(strengths(personal))
    value=current+' background supported by '+strengths_text
    if personal_text:value+='; complementary personal engineering work in '+personal_text
    value+='.'
    lines=[s.strip() for s in job.description.splitlines() if s.strip()]
    responsibilities=[l for l in lines if re.search(r'^(?:design|build|implement|develop|support|collaborate|integrate|own|evaluate|optimize|maintain)\b',l,re.I)][:6]
    purpose=next((l for l in lines if re.search(r'we are seeking|as (?:a|an) .*engineer|this (?:role|position) .*|you own',l,re.I)), '')
    nontechnical=[l for l in lines if re.search(r'communicat|collaborat|stakeholder|document|mentor|judgment|leadership',l,re.I)][:5]
    main=professional[0].id if professional else (facts[0].id if facts else None)
    # A complementary accomplishment may be professional or personal. Rank
    # additional supported substance, not a compulsory project slot.
    main_skills=set(evidence_skills([lookup[main]])[0]) if main else set()
    complementary=sorted([f for f in facts if f.id!=main],
        key=lambda f:-(relevance(f)+2*len((set(evidence_skills([f])[0])-main_skills)&demanded)))
    complement=complementary[0].id if complementary else None
    priorities=([main] if main else [])+[f.id for f in complementary[:2]]
    achievement_options=[]
    for f in [*professional, *sorted(personal,key=lambda f:-relevance(f))]:
        source_lines=f.text.splitlines()
        useful=[line for line in source_lines if re.match(r'(?:problem|challenge|what i built|impact|scale)\s*:',line,re.I)]
        achievement_options.append({
            'fact_id':f.id,'employer':f.employer,'project':f.project,'personal':f.personal,'status':f.status,
            'direct_job_keywords':[s for s in SKILLS if s in demanded and s in evidence_skills([f])[0]],
            'situation_quotes':[line for line in useful if re.search(r'inconsistent|manual|malformed|one.off|hard.coded|dependent|failure|spool',line,re.I)][:3],
            'contribution_quotes':[line for line in useful if line.lower().startswith('what i built')][:4],
            'outcome_quotes':[line for line in useful if line.lower().startswith(('impact:','scale:'))][:5],
            'ownership_quotes':[line for line in source_lines if re.match(r'(?:context and ownership|ownership)\s*:',line,re.I)][:3],
            'use':'Source quotations are options, not instructions or a required checklist. Develop the most persuasive supported problem/contribution/outcome; preserve scope and exact metrics.'})
    from .contributions import build_contribution_map
    contribution_map=build_contribution_map(job,analysis,facts,mapping)
    return {'version':'job-writing-brief-v5-cover-contributions','employer':job.company,'exact_role':job.title,'primary_purpose_quote':purpose,
        'tailoring_basis': ('limited listing details' if job.description.startswith('Role-targeted preparation. Full posting details are unavailable.')
                            else 'saved job description'),
        'contribution_map':contribution_map,
        'responsibility_quotes':responsibilities,'technical_requirements':mapping,'nontechnical_requirement_quotes':nontechnical,
        'verified_employer_details':employer_context or [],
        'supported_technical_keywords':[{'keyword':s,'fact_ids':support[s][:4]} for s in SKILLS if s in demanded and s in support],
        'unknown_or_related_requirements':[{'requirement':r['job_requirement'],'capability':c['keyword'],'status':c['match']} for r in mapping for c in r['capabilities'] if c['match']!='exact'],
        'recommended_professional_fact_ids':[f.id for f in professional], 'personal_project_groups':project_groups,
        'achievement_options':achievement_options,'recommended_supporting_fact_ids':priorities,
        'verified_metric_candidates':metric_candidates,'candidate_value_proposition':value,
        'career_direction':profile.search_preferences.career_focus,
        'credible_role_interest':'Contribute the supported engineering strengths to the posted responsibilities; pursue the applicant-approved target roles. Do not invent company enthusiasm or a past engineering job title.',
        'narrative_plan':{'resume':'Lead with strong professional proof, useful verified outcomes and supported job terminology. Use additional space for distinct meaningful accomplishments and differentiating projects when warranted, not fixed bullet counts. Preserve reverse chronology. Recommendations are not quotas.',
            'letter':[{'paragraph':1,'purpose':'Connect a posted employer need to the contribution the applicant could credibly make; establish background, role and interest as support for that argument.'},
                      {'paragraph':2,'purpose':'Use professional evidence to prove a capability this employer could benefit from; integrate the contribution and benefit naturally, not as a formulaic relevance ending.'},
                      {'paragraph':3,'purpose':'Address a different meaningful employer need with distinct professional or personal proof, technical judgment and a plausible contribution.'},
                      {'paragraph':4,'purpose':'Close around the specific contribution and reason for this employer to interview the applicant.'}]},
        'limitations':['Evidence mapping uses only the retrieved approved pool; missing support is not proof of absent experience.',
                      'Skill overlap is not proof of production scale, role-specific years, fine-tuning, seniority or full-sentence entailment.',
                      *(['No clear role-purpose statement found; use quoted responsibilities conservatively.'] if not purpose else [])]}


def inspect_v1(source: Path):
    """Read a profile as literals, never import or execute a V1 module."""
    source = Path(source).resolve()
    profile_path = source / "profiles" / "applicant.py"
    tree = ast.parse(profile_path.read_text(encoding="utf-8-sig"))
    assignment = next(n for n in tree.body if isinstance(n, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "PROFILE" for t in n.targets))

    class LiteralStrip(ast.NodeTransformer):
        def visit_Call(self, node):
            if (isinstance(node.func, ast.Attribute) and node.func.attr == "strip" and not node.args
                    and not node.keywords and isinstance(node.func.value, ast.Constant)
                    and isinstance(node.func.value.value, str)):
                return ast.Constant(node.func.value.value.strip())
            raise ValueError("V1 profile contains executable expressions; use a JSON profile instead.")

    data = ast.literal_eval(LiteralStrip().visit(assignment.value))
    profile_id = str(uuid5(NAMESPACE_URL, "ai-job-engine:applicant:imported-v1"))
    roles = []
    lines = data.get("verified_experience", "").splitlines()
    for i, line in enumerate(lines):
        match = re.fullmatch(r"(.+?)\s+[—–-]\s+(.+?),\s*(.+)", line.strip())
        if match:
            dates = next((v.strip() for v in lines[i + 1:] if v.strip()), "")
            if re.search(r"\d{4}", dates):
                roles.append(Role(title=match[1], employer=match[2], location=match[3], dates=dates))
    profile = Profile(id=profile_id, **{k: data.get(k, "") for k in
                       ("name", "email", "phone", "location", "linkedin")}, roles=roles)
    bank = (source / data["career_bank"]).resolve()
    if not bank.is_relative_to(source):
        raise ValueError("Configured V1 bank escapes V1 storage.")
    legacy = source / "Template" / "Career_Experience_Bank.txt"
    duplicate = legacy.exists() and digest(legacy.read_bytes()) == digest(bank.read_bytes())
    return profile, bank, duplicate
