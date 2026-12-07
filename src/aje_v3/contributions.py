"""Source-linked employer needs and cautious contribution options, not promises.

These deterministic planning suggestions use the saved posting and approved
completed evidence only. They never change qualifications or resume selection.
"""
import re


# Need label, posting trigger, evidence trigger, capability keys, contribution,
# potential benefit. These are internal reasoning aids, never required prose.
THEMES = (
    ('model_boundaries', 'Decide what should use AI and what code should control',
     r'does not need AI|right approach|technical decision|build vs',
     r'deterministic|factual boundaries|factual selections', ('LLMs','Python'),
     'Bring experience separating code-controlled facts and calculations from model-generated explanations.',
     'Clearer boundaries around model responsibilities and more inspectable decisions.'),
    ('data_quality', 'Validate inputs and data assets',
     r'data.quality|quality validations|accurate, consistent|data tests',
     r'\bQC\b|quality|validat|missing values', ('Data quality','SQL'),
     'Apply verified ingestion and validation experience to standardizing inputs and checking problems before downstream use.',
     'Earlier visibility into data issues and more dependable downstream inputs.'),
    ('pipeline_delivery', 'Build and support data pipelines and transformations',
     r'data pipelines|ETL/ELT|context augmentation pipelines|data warehouse solutions',
     r'ingest|\bETL\b|transform', ('Data pipelines','SQL','Python','Data modeling'),
     'Contribute experience building reusable ingestion and transformation workflows within the actual supported tools.',
     'More consistent, reusable data preparation and delivery.'),
    ('model_validation', 'Evaluate model output quality and investigate failures',
     r'evaluation and optimization|output quality|evaluate.*LLM|model.output',
     r'validat|structured response|fallback|model.call', ('LLMs','Software testing'),
     'Bring local model-output validation, source-grounding and failure-investigation experience to assistant workflows.',
     'Better visibility into unsupported outputs and evidence for investigating failures.'),
    ('workflow_reliability', 'Monitor and support dependent workflows',
     r'workflow orchestration|monitoring|troubleshooting|log analysis|production operations',
     r'orchestrat|dependency|monitor|schedul|recover', ('Orchestration','Scheduling','Python','SQL'),
     'Apply verified dependency sequencing, monitoring and warning-path experience to observable workflows.',
     'Clearer operational status and earlier visibility into delayed or failed work.'),
    ('stakeholder_delivery', 'Deliver usable data solutions with business partners',
     r'collaborate with business|business users|product partners|business stakeholders',
     r'nontechnical|self.service|requester|train|account team', ('Python','SQL','Stakeholder communication'),
     'Bring experience translating user requirements into reusable data workflows and supporting independent use.',
     'Data delivery that business users can understand and use with less repeated manual intervention.'),
)


def build_contribution_map(job, analysis, facts, requirement_map):
    from .qualification import SKILLS, evidence_skills
    facts=[f for f in facts if f.status=='completed']
    lines=[line.strip() for line in job.description.splitlines() if line.strip()]
    # Prefer responsibility statements over qualifications/marketing. Quoted
    # source text remains exact, including any unsupported tools in the posting.
    def quoted_need(pattern):
        hits=[line for line in lines if re.search(pattern,line,re.I)]
        return next((line for line in hits if re.match(r'(?:design|build|implement|support|collaborate|evaluation|as a|you recommend)',line,re.I)),next(iter(hits),None))
    rows=[]
    for key,label,job_pattern,fact_pattern,keys,contribution,benefit in THEMES:
        quote=quoted_need(job_pattern)
        if not quote:continue
        candidates=[]
        for fact in facts:
            supported=evidence_skills([fact])[0]
            matches=[s for s in keys if s in supported]
            if not matches or not re.search(fact_pattern,fact.text,re.I):continue
            if key.startswith('model_') and 'LLMs' not in supported:continue
            source_lines=[line for line in fact.text.splitlines() if re.match(r'(?:what i built|impact|scale)\s*:',line,re.I)]
            proof=[line for line in source_lines if re.search(fact_pattern,line,re.I)]
            if not proof:continue
            outcomes=[line for line in source_lines if line.lower().startswith(('impact:','scale:'))]
            candidates.append((len(matches)+(1 if not fact.personal else 0),fact,matches,proof[:2],outcomes[:2]))
        candidates.sort(key=lambda row:-row[0])
        if not candidates:continue
        expectations=[s for s,pattern in SKILLS.items() if re.search(pattern,quote,re.I)]
        available=evidence_skills(facts)[0]
        unknown=[s for s in expectations if s not in available]
        evidence=[{'fact_id':f.id,'employer':f.employer,'project':f.project,'personal':f.personal,
                   'candidate_capabilities':matches,'achievement_quotes':proof,'outcome_quotes':outcomes,
                   'ownership_quotes':[line for line in f.text.splitlines() if re.match(r'(?:context and ownership|ownership)\s*:',line,re.I)][:2]}
                  for _,f,matches,proof,outcomes in candidates[:2]]
        rows.append({'id':key,'employer_need':label,'job_quote':quote,'need_basis':'explicit posting responsibility or expectation',
            'interpretation':'The potential benefit below is a reasonable engineering interpretation, not a claim about an existing company problem.',
            'technical_expectations':expectations,'candidate_capability_basis':'verified completed evidence, within its professional/personal scope',
            'verified_achievements':evidence,
            'match_scope':'Transferable to the whole responsibility; unsupported tools/production scope remain unverified.' if unknown or any(e['personal'] for e in evidence) else 'Direct support for the listed capabilities, not proof of the whole responsibility.',
            'plausible_contribution':contribution,'potential_employer_benefit':benefit,
            'benefit_status':'plausible future benefit, not a demonstrated employer result or guarantee',
            'unsupported_in_this_need':unknown})
    # AI judgment/evaluation needs pair with professional input/pipeline proof;
    # other roles retain the order of their main data responsibilities.
    if any(row['id']=='model_boundaries' for row in rows):
        order={'pipeline_delivery':0,'data_quality':0,'model_boundaries':1,'model_validation':2}
        rows.sort(key=lambda row:order.get(row['id'],10))
    else:
        order={'pipeline_delivery':0,'data_quality':1,'workflow_reliability':2,'stakeholder_delivery':3}
        rows.sort(key=lambda row:order.get(row['id'],10))
    uncertainties=[{'job_requirement':r['job_requirement'],
        'unverified_capabilities':[{'keyword':c['keyword'],'status':c['match']} for c in r['capabilities'] if c['match']!='exact'],
        'scope_review_required':r['manual_review']}
        for r in requirement_map if r['manual_review'] or any(c['match']!='exact' for c in r['capabilities'])]
    return {'version':'employer-contribution-map-v5','employer':job.company,'position':job.title,
        'central_argument':'Start from these posted needs, propose contributions within actual supported scope, and use achievements to establish credibility. The letter must give this employer reasons to interview the applicant.',
        'needs':rows[:3],'uncertainties':uncertainties,
        'boundaries':['Only job_quote is a statement from the employer; interpretation, contribution and benefit are labeled planning suggestions.',
                      'Never promise future numeric gains, production AI experience, full senior-role coverage or unverified technology expertise.',
                      'Use approved applicant-specific exemplars for style only; they establish no facts or company details.',
                      'This bounded map does not exhaust the posting or change any qualification decision.']}
