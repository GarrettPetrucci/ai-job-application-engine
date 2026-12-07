"""Original V3 writing contracts and deterministic analysis. Providers are injected in fixtures."""
import json
import re
from typing import Protocol
from .models import Analysis, Draft, Fact, JobInput, Profile, Requirement

PROMPT_VERSION = "structured-writing-system-v7-atomic-supported-skills"


ANALYSIS_VERSION = "exact-jd-phrases-v2"


class ProviderError(RuntimeError):
    """Safe-to-display provider error, deliberately excluding response bodies/keys."""


class Writer(Protocol):
    def write(self, job: JobInput, profile: Profile, analysis: Analysis, facts: list[Fact]) -> Draft: ...


class Analyzer(Protocol):
    def analyze(self, job: JobInput) -> Analysis: ...


def strict_schema(model):
    """Responses strict schemas require every declared property to be required."""
    schema = model.model_json_schema()

    def visit(value):
        if isinstance(value, dict):
            value.pop("default", None)
            if value.get("type") == "object":
                value["additionalProperties"] = False
                value["required"] = list(value.get("properties", {}))
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(schema)
    return schema


def local_draft_schema(profile, facts):
    """Constrain local generation to the approved names and citation IDs."""
    from copy import deepcopy
    schema = strict_schema(Draft)
    definitions = schema['$defs']
    approved = [fact for fact in facts if fact.status != 'planned']
    if not approved:
        return schema  # Existing evidence/validation gates remain authoritative.
    definitions['Claim']['properties']['fact_ids']['items']['enum'] = sorted({fact.id for fact in approved})
    for field, definition, key, values in (
        ('experience','Experience','employer',
         {role.employer for role in profile.roles if any(
             not fact.personal and fact.employer.casefold()==role.employer.casefold() for fact in approved)}),
        ('projects','Project','name',
         {name for fact in approved if fact.personal and fact.project
          for name in (fact.project,fact.project.partition(' / ')[0])}),
    ):
        if values:
            definitions[definition]['properties'][key]['enum'] = sorted(values)
            scoped_sections = []
            for name in sorted(values):
                scoped_facts = [fact for fact in approved if (
                    not fact.personal and fact.employer.casefold() == name.casefold() if field == 'experience'
                    else fact.personal and name in {fact.project,fact.project.partition(' / ')[0]})]
                section = deepcopy(definitions[definition])
                section['properties'][key]['enum'] = [name]
                claim = deepcopy(definitions['Claim'])
                claim['properties']['fact_ids']['items']['enum'] = sorted({fact.id for fact in scoped_facts})
                section['properties']['bullets']['items'] = claim
                scoped_sections.append(section)
            schema['properties'][field]['items'] = {'anyOf':scoped_sections}
        else:
            schema['properties'][field]['maxItems'] = 0
    return schema


def writing_input(job, profile, analysis, facts, employer_context=None, revision_context=None):
    # Contact data is added by Python; hosted writing does not need it.
    from .evidence import build_writing_brief
    brief=build_writing_brief(job,profile,analysis,facts,employer_context)
    return json.dumps({"writing_spec_version":PROMPT_VERSION,
        "B_applicant_context":{"voice":profile.writing_voice.model_dump(),
            "approved_profile_history":{"roles":[r.model_dump() for r in profile.roles],
                                        "education":[e.model_dump() for e in profile.education]},
            "career_direction":profile.search_preferences.career_focus,
            "approved_target_titles":profile.search_preferences.target_titles},
        "C_job_context":{"job":job.model_dump(),"analysis":analysis.model_dump(),
                         "verified_employer_context":employer_context or []},
        "D_evidence":{"approved_evidence":[f.model_dump() for f in facts if f.status!='planned'],"writing_brief":brief},
        "revision_context":revision_context or {}},ensure_ascii=False)


def local_writing_input(job, profile, analysis, facts, revision_context):
    """Send the local model exact excerpts without repeating the full writing brief."""
    from .evidence import build_writing_brief

    brief = build_writing_brief(job,profile,analysis,facts)
    achievement_by_fact = {}
    for option in brief['achievement_options']:
        selected = achievement_by_fact.setdefault(option['fact_id'], [])
        for field in ('contribution_quotes','outcome_quotes','ownership_quotes','situation_quotes'):
            selected.extend(quote for quote in option[field] if isinstance(quote,str))
    evidence = []
    eligible = [fact for fact in facts if fact.status!='planned']
    budget = min(2200,12000//max(1,len(eligible)))
    for fact in eligible:
        excerpts = []
        for quote in dict.fromkeys(achievement_by_fact.get(fact.id,[]) + fact.text.splitlines()):
            if quote and quote in fact.text and len(quote) <= budget-sum(map(len,excerpts)):
                excerpts.append(quote)
        evidence.append({'id':fact.id,'employer':fact.employer,'project':fact.project,
                         'personal':fact.personal,'status':fact.status,
                         'quotes':excerpts or [fact.text[:budget]]})
    voice = profile.writing_voice.model_dump()
    voice['cover_letter_exemplar'] = voice.get('cover_letter_exemplar','')[:900]
    repair = {}
    if revision_context.get('previous_draft'):
        repair = {'previous_draft':revision_context['previous_draft'],
                  'hard_failures':[{key:issue.get(key,'') for key in ('rule','message','quote')}
                                   for issue in revision_context.get('validation',{}).get('issues',[])
                                   if issue.get('severity','HARD_FAIL')=='HARD_FAIL'][:12]}
    return json.dumps({'job':{'company':job.company,'title':job.title,
                              'requirements':[item.phrase[:400] for item in analysis.requirements[:12]],
                              'focus':str(brief['primary_purpose_quote'])[:600]},
                       'writing_voice':voice, 'evidence':evidence, 'repair':repair},
                      ensure_ascii=False,separators=(',',':'))


class DeterministicAnalyzer:
    """Transparent lexical baseline; not a qualification score or model inference."""
    def analyze(self, job):
        from .qualification import SKILLS, requirement_lines
        lines = requirement_lines(job.description,exact_quotes=True)
        if not lines:
            phrases = [s.strip(" \t-*•") for s in re.split(r"[\n.!?]+", job.description) if len(s.strip()) >= 12][:15]
            lines = [(p, "preferred" if "prefer" in p.casefold() else "required") for p in phrases]
        # Preserve required-before-preferred order within the bounded contract.
        lines = sorted(enumerate(lines), key=lambda pair: (pair[1][1] != "required", pair[0]))
        requirements = [Requirement(phrase=p, priority=priority) for _, (p, priority) in lines[:25]]
        keywords = list(dict.fromkeys(m.group(0) for pattern in SKILLS.values()
                                      for m in re.finditer(pattern, job.description, re.I)))
        if not keywords:
            keywords = list(dict.fromkeys(re.findall(r"\b[a-zA-Z]{5,}\b", job.description)))[:12]
        return Analysis(requirements=requirements, keywords=keywords[:30])


class DemoWriter:
    """Offline plumbing demonstration using exact evidence excerpts, never a live model."""
    metadata = {"provider": "demo", "model": "deterministic-excerpts-v1"}

    def write(self, job, profile, analysis, facts):
        if profile.name != "Example Applicant":
            raise ProviderError("Demo writer is restricted to the synthetic Example Applicant profile.")
        from .models import Claim, Experience
        chosen = [f for f in facts if not f.personal][:2]
        if not chosen:
            raise ProviderError("Demo needs synthetic employment evidence.")

        def excerpt(fact):
            line = fact.text.splitlines()[0]
            return line.split(": ", 1)[-1]

        claims = [Claim(text=excerpt(f), fact_ids=[f.id]) for f in chosen]
        skill_fact = next((f for f in chosen if "SQL" in f.text), chosen[0])
        grouped = {}
        for fact, claim in zip(chosen, claims):
            grouped.setdefault(fact.employer, []).append(claim)
        return Draft(summary=claims[0], skills=[Claim(text="SQL", fact_ids=[skill_fact.id])],
                     experience=[Experience(employer=k, bullets=v) for k, v in grouped.items()],
                     letter=[claims[0], claims[-1], claims[0]])

def configured_writer(workspace, settings):
    raise ProviderError("Use the injected fixture writer.")
