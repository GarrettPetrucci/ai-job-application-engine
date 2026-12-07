"""Approved applicant answers: conservative meaning matching, no LLM or credentials."""
import hashlib
import re

from .models import ApplicantAnswer

OPTIONAL_DEMOGRAPHIC_POLICY='Use approved demographic facts; otherwise prefer non-disclosure or leave blank.'


AI_SHORT = ("I used AI tools to assist with drafting and tailoring my application materials to the position. "
            "The qualifications, experience, and accomplishments presented are based on my actual background, "
            "and I take responsibility for the accuracy of the information submitted.")
AI_DETAILED = ("I use AI tools to assist with drafting, refining, and tailoring my application materials to specific positions. "
               "These tools help me organize my experience, improve clarity, and communicate how my qualifications align with a company's requirements.\n\n"
               "The information used to create these materials comes from my documented professional experience, technical skills, and independent projects. "
               "AI assists with presenting that information effectively, but it is not used to invent qualifications, exaggerate accomplishments, "
               "or misrepresent my contributions. I remain responsible for the accuracy of the information provided.")

MEANINGS = ('work_authorization_us','visa_sponsorship_us','citizenship_us','notice_period','availability',
            'salary_text','salary_numeric','salary_minimum','resume_location','application_display_location','residential_address_policy',
            'relocation_consider','work_arrangement','onsite_five_days','schedule_preferences','business_travel',
            'background_check_willingness','excluded_companies','hands_on.aws','hands_on.airflow','hands_on.snowflake',
            'hands_on.dbt','ai_materials_boolean','ai_materials_short','ai_materials_detailed',
            'non_compete','non_solicitation','other_restrictive_covenants','employment_freedom',
            'confidentiality','conflict_of_interest','demographic_race','demographic_hispanic_latino','demographic_protected_veteran','demographic_veteran',
            'demographic_disability','demographic_transgender','demographic_gender','demographic_pronouns',
            'demographic_lgbtq','demographic_sexual_orientation','recruiting_text_application','approved_cover_letter_policy','optional_demographic_disclosure',
            'current_employer','recent_employer','discovery_source')


def normalize_question(question):
    return ' '.join(re.sub(r'[^a-z0-9]+',' ',question.casefold()).split())


def exact_meaning(question):
    return 'exact.'+hashlib.sha256(normalize_question(question).encode()).hexdigest()


def _approved_age_month():
    from datetime import datetime,timezone
    now=datetime.now(timezone.utc)
    # Conservatively withhold at the UTC/New York month boundary (at most
    # five hours), and expire early rather than carry a dated age forward.
    return None if now.day==1 and now.hour<5 else now.strftime('%Y_%m')


def restriction_question(question):
    """Bounded present-tense legal questions; unknown clauses are never discarded."""
    q=normalize_question(question)
    q=re.sub(r'\bnon ?(?:compete|competition)\b','non compete',q)
    q=re.sub(r'\bnon ?solicit(?:ation)?\b','non solicitation',q)
    q=re.sub(r'\bnon ?disclosure\b','non disclosure',q)
    if re.fullmatch(r'are you (?:legally )?free to (?:work for|accept employment (?:with|from)) (?:any|another) (?:company|employer)',q):
        return (('employment_freedom',),False,False)
    prefix=r'(?:are you (?:currently )?(?:subject to|bound by|under|a party to)|do you (?:currently )?have) (?:any |an? )?'
    inverse=r'are you (?:currently )?free (?:of|from) (?:any |an? )?'
    match=re.fullmatch('('+prefix+'|'+inverse+')(.*)',q)
    if not match:return None
    body=match[2];limited=False
    effect=(r' (?:that|which) (?:could|would|may|might|can) (?:limit|restrict|prevent|prohibit) '
            r'(?:your ability to (?:work for (?:us|our company|another employer)|accept employment(?: with us)?|perform (?:this|the) (?:role|job))'
            r'|you from (?:working for (?:us|our company|another employer)|accepting employment(?: with us)?))'
            r'(?: if hired)?')
    effect_match=re.search(effect+'$',body)
    if effect_match:body=body[:effect_match.start()];limited=True
    body=re.sub(r' with (?:your |a |any )?(?:current|former|previous)(?: or (?:current|former|previous))? employer$','',body)
    nouns={
        'non_compete':r'non compete', 'non_solicitation':r'non solicitation',
        'other_restrictive_covenants':r'(?:other )?restrictive covenants?',
        'confidentiality':r'confidentiality|non disclosure|ndas?',
        'conflict_of_interest':r'conflicts? of interest',
    }
    found=[]
    for key,pattern in nouns.items():
        if re.search(r'\b(?:'+pattern+r')\b',body):
            found.append(key);body=re.sub(r'\b(?:'+pattern+r')\b',' ',body)
    # Only lists of known categories compose, and only all-negative facts are
    # combined below. Extra duties, time scopes or legal categories stay out.
    if not found or not re.fullmatch(r'(?:\s|\b(?:or|and|both|any|a|an|agreements?|clauses?|obligations?|restrictions?)\b)*',body):return None
    return (tuple(found),match[1].startswith('are you ') and 'free ' in match[1],limited)


def restriction_answer(field,profile,answers,application_id,spec,explicit_ids):
    meanings,inverse,limited=spec
    def approved(meaning):
        rows=[a for a in answers if a.applicant_id==profile.id and a.meaning==meaning
              and a.scope_application_id in {'',application_id}]
        rows=[a for a in rows if a.scope_application_id==application_id] or rows
        if len(rows)!=1:return None
        entry=rows[0]
        explicit=entry.id in explicit_ids and normalize_question(entry.question)==normalize_question(field['label'])
        return entry if entry.status=='APPROVED' and (entry.auto_reuse or explicit) else None
    exact=approved(exact_meaning(field['label']))
    entries=[approved(meaning) for meaning in meanings]
    missing=[meaning for meaning,entry in zip(meanings,entries) if entry is None]
    attention=lambda reason:{'classification':'Needs Attention','reason':reason}
    boolean=lambda entry:entry.response_kind in {'boolean','text'} and entry.response in {'Yes','No'}
    if field['type']=='number':return attention('A legal response cannot be inferred as a number.')
    if exact and boolean(exact):
        entry=exact;support=[];value=entry.response
        if not missing and all(boolean(a) and a.response=='No' for a in entries):
            expected='Yes' if inverse else 'No'
            if value!=expected:return attention('Exact and reusable restriction answers conflict; review the approved records.')
            support=entries
    else:
        if missing:return attention('Explicit reusable approval missing for: '+', '.join(missing)+'. Other restriction facts do not establish these answers.')
        if 'other_restrictive_covenants' in meanings and not limited:
            return attention('The approved other-covenants answer covers employment-limiting restrictions only; this question is broader.')
        if any(not boolean(a) for a in entries):return attention('Restriction answers must be explicitly approved Yes/No facts.')
        if len(entries)>1 and any(a.response!='No' for a in entries):
            return attention('A combined question involving an affirmative restriction requires specific review.')
        if limited and any(a.response!='No' for a in entries) and meanings!=('employment_freedom',):
            return attention('Having an agreement does not establish whether it limits this employment.')
        entry=entries[0];support=entries[1:];value=entry.response
        if inverse:value='Yes' if value=='No' else 'No'
    if (field.get('maxlength') or 0)>0 and len(value)>field['maxlength']:return attention('The approved legal response exceeds this field limit.')
    return {'classification':'Verified','source':'approved Answer Bank','source_type':'approved_fact','value':value,
            'answer_id':entry.id,'answer_revision':entry.revision,'meaning':entry.meaning,
            'supporting_answers':[{'answer_id':a.id,'answer_revision':a.revision} for a in support]}


def review_only(question):
    return bool(re.search(r'\b(?:consent|authorize (?:us|the company|my employer)|i authorize|i agree|certify|waiver|'
                          r'gender|racial|ethnic|sexual orientation|transgender|disability|veteran|medical|'
                          r'password|passcode|credentials|social security|residential address|legal address|street address|'
                          r'personally reviewed|reviewed (?:all|each|every)|i (?:have )?reviewed)\b',question,re.I))


def question_meaning(question):
    # Legal examples may introduce another restriction. Parse the full wording
    # before applying the existing non-legal parenthetical normalization.
    legal=restriction_question(question)
    if legal and len(legal[0])==1 and not legal[1]:
        # Entry editing must not store a reversed or differently scoped answer
        # as the canonical present-tense existence fact.
        if legal[0]==('other_restrictive_covenants',):
            if legal[2]:return legal[0][0]
        elif not legal[2]:return legal[0][0]
    from .semantic_answers import semantic_meaning
    semantic=semantic_meaning(question)
    if semantic:return semantic
    question=re.sub(r'\((?:e\.g\.|for example)[^)]*\)','',question,flags=re.I)
    q=normalize_question(question)
    us=r'(?:the )?(?:united states(?: of america)?|u s|us|usa)'
    patterns={
        'demographic_race':[r'race',r'what is your race',r'please identify your race',
            r'which race(?:s| s)? do you identify with(?: please select all that apply(?: select all that apply)?)?'],
        'demographic_race_ethnicity':[r'race and ethnicity'],
        'demographic_hispanic_latino':[r'(?:are you )?hispanic (?:or )?latino'],
        'demographic_protected_veteran':[r'veteran status',r'(?:are you a )?protected veteran(?: status)?'],
        'demographic_veteran':[r'are you a veteran'],
        'demographic_disability':[r'disability status',r'do you (?:currently )?have a disability',
            r'do you have a disability can be a physical or mental condition that substantially limits a major life activity such as walking talking seeing hearing or learning or operation of a major bodily function'],
        'demographic_transgender':[r'(?:do you )?identify as transgender',r'are you transgender'],
        'demographic_gender':[r'gender(?: identity)?',r'what is your gender(?: identity)?',r'how would you describe your gender identity'],
        'demographic_sexual_orientation':[r'sexual orientation',r'what is your sexual orientation'],
        'demographic_lgbtq':[r'do you identify as lgbtq',r'lgbtq identification'],
        'demographic_pronouns':[r'pronouns',r'what are your pronouns'],
        'demographic_age_range':[r'what is your age range'],
        'demographic_age':[r'age',r'what is your age',r'how old are you'],
        'recruiting_text_application':[
            r'(?:do you consent|i consent) to receive application related text messages',
            r'(?:do you consent|i consent) to receive (?:recruiting|recruitment) text messages (?:about|regarding) my application',
            r'may we contact you (?:by|via) text (?:about|regarding) your application'],
        'work_authorization_us':[
            rf'are you (?:currently )?(?:legally )?(?:authorized|permitted|eligible) to work in {us}',
            rf'do you have (?:the )?(?:legal right|authorization) to work in {us}',
            rf'can you (?:legally )?work in {us}(?: today| currently)?'],
        'citizenship_us':[rf'are you (?:a |an )?{us} citizen'],
        'visa_sponsorship_us':[
            r'will you require tfd sponsorship to continue your employment either now or at any point in the future',
            r'will you (?:now or in the future |now or at any time in the future )?require (?:employment visa |visa )?sponsorship(?: for employment visa status)?',
            rf'do you (?:now or in the future )?(?:need|require) (?:employment visa |visa )?sponsorship(?: to work in {us})?'],
        'salary':[r'(?:what (?:is|are) your )?(?:desired (?:annual (?:base )?)?salary|salary expectations|desired salary range|salary expectation|expected annual (?:base )?salary|expected salary)'],
        'notice_period':[r'(?:what is your )?notice period',r'how (?:much|many weeks of) notice (?:do you need|is required)(?: to (?:give|start))?'],
        'availability':[r'when (?:can|could) you start(?: work)?',r'(?:what is your )?(?:availability|earliest start date)',r'when (?:are|would) you (?:be )?available to start'],
        'immediate_start':[r'(?:can|could|are) you (?:start|available to start) immediately'],
        'relocation_consider':[r'are you willing to (?:consider )?relocat(?:e|ion)'],
        'background_check_willingness':[r'are you willing to (?:complete|undergo|participate in) (?:a )?standard pre employment background check'],
        'work_arrangement':[r'(?:what is your )?preferred work arrangement',r'what work arrangements are you open to'],
        'onsite_five_days':[r'are you willing to work (?:fully )?(?:onsite|on site|in (?:the )?office) (?:five|5) days (?:a|per) week'],
        'schedule_preferences':[r'(?:what are your )?(?:working hours|schedule) preferences'],
        'business_travel':[r'are you willing to travel(?: for business)?'],
    }
    for meaning,choices in patterns.items():
        if any(re.fullmatch(pattern,q) for pattern in choices):return meaning
    for name,pattern in [('aws',r'(?:aws|amazon web services)'),('airflow',r'(?:apache )?airflow'),('snowflake','snowflake'),('dbt','dbt')]:
        if re.fullmatch(r'(?:do you have|have you had) (?:any )?(?:direct )?(?:hands on |production )?experience (?:with|using|in) '+pattern,q):
            return 'hands_on.'+name
        if re.fullmatch(r'(?:how many )?years of (?:direct )?hands on experience (?:with|using|in) '+pattern,q):
            return 'hands_on.'+name
    if ('ai' in q.split() or 'artificial intelligence' in q) and re.search(r'\b(?:application materials|application writing|resume|cover letter)\b',q):
        if not re.search(r'\b(?:assessment|interview|test|prohibit|without|not use|never|not permitted|review\w*|verif\w*|certif\w*|attest|'
                         r'guarantee|independently|entirely|solely|exclusively|false|fabricat\w*|misrepresent\w*|invent\w*|exaggerat\w*)\b|'
                         r'\band (?:are|do|did|have|can|will|were|is|has)\b',q):
            if re.match(r'(?:did|do|have|were) you\b',q) and re.search(r'\b(?:use|used|assist|assisted)\b',q):return 'ai_materials_boolean'
            if re.match(r'(?:briefly )?(?:how|describe|explain|provide)\b',q) and re.search(r'\b(?:use|used|assist|assisted)\b',q):return 'ai_materials_text'
    return None


def demographic_answer(field,profile,answers,application_id,meaning):
    """Explicit facts and bounded optional non-disclosure; never infer identity."""
    def approved(key):
        rows=[a for a in answers if a.applicant_id==profile.id and a.meaning==key and a.scope_application_id in {'',application_id}]
        rows=[a for a in rows if a.scope_application_id==application_id] or rows
        return rows[0] if len(rows)==1 and rows[0].status=='APPROVED' and rows[0].auto_reuse else None
    def result(entry,value,*,support=(),preference=False):
        preference=preference or normalize_question(entry.response) in {'prefer not to disclose','prefer not to answer'}
        return {'classification':'Verified','source':'approved demographic non-disclosure preference' if preference else 'approved Answer Bank',
            'source_type':'preference' if preference else 'approved_fact','value':value,
            'answer_id':entry.id,'answer_revision':entry.revision,'meaning':entry.meaning,
            'supporting_answers':[{'answer_id':a.id,'answer_revision':a.revision} for a in support]}
    options=[o['label'].strip() for o in field.get('options',[])]
    entry=approved(meaning);support=[];wanted=[]
    if meaning in {'demographic_age','demographic_age_range'}:
        # A stated age in one month is not a date of birth or perpetual fact.
        month=_approved_age_month()
        entry=approved('demographic_age.'+month) if month else None
        if entry and entry.response.isdigit():
            if meaning=='demographic_age_range':
                bands=[o for o in options if re.fullmatch(r'\d+\s*[-–]\s*\d+(?: years(?: old)?)?',o)]
                matches=[o for o in bands if (lambda bounds:bounds[0]<=int(entry.response)<=bounds[1])([int(n) for n in re.findall(r'\d+',o)])]
                if len(matches)==1:return result(entry,matches[0])
                entry=None
            elif field['type']=='number':return result(entry,entry.response)
    if meaning=='demographic_race_ethnicity':
        entry=approved('demographic_race');ethnicity=approved('demographic_hispanic_latino')
        if entry and ethnicity:
            support=[ethnicity]
            if ethnicity.response=='No':wanted=[entry.response+' (Not Hispanic or Latino)',entry.response]
            elif ethnicity.response=='Yes':wanted=['Hispanic or Latino']
    elif entry:
        wanted=[entry.response]
        if meaning=='demographic_race' and entry.response not in options:
            ethnicity=approved('demographic_hispanic_latino')
            if ethnicity and ethnicity.response=='No':
                wanted.append(entry.response+' (Not Hispanic or Latino)');support=[ethnicity]
        if meaning=='demographic_protected_veteran' and entry.response=='No':
            wanted+=['I am not a protected veteran','Not a protected veteran']
        if meaning=='demographic_veteran' and entry.response=='No':
            wanted+=['I am not a veteran','Not a veteran','I am not a U.S. veteran','I am not a US veteran']
        if normalize_question(entry.response) in {'prefer not to disclose','prefer not to answer'}:
            wanted+=['Prefer not to disclose','Prefer not to answer','I do not wish to answer',"I don't wish to answer",'Decline to self-identify']
        if meaning=='demographic_gender' and normalize_question(entry.response) in {'man','male'}:
            wanted+=['Man','Male']
        if meaning=='demographic_gender' and normalize_question(entry.response) in {'woman','female'}:
            wanted+=['Woman','Female']
        # A current disability "No" does not establish never having had one.
        # Such compound options require their own explicit historical evidence.
    if entry and wanted:
        # Prefer the literal approved choice if both a literal and synonym exist.
        literal=[o for o in options if normalize_question(o)==normalize_question(entry.response)]
        matches=literal or [o for o in options if normalize_question(o) in {normalize_question(w) for w in wanted}]
        if len(matches)==1:return result(entry,matches[0],support=support,
            preference=normalize_question(entry.response) in {'prefer not to disclose','prefer not to answer'})
        if not options and field['type'] in {'text','textarea'} and meaning!='demographic_race_ethnicity':
            return result(entry,entry.response)
        if not options and field['type'] in {'combobox','select-one'}:
            return {'classification':'Needs Attention','reason':'Approved demographic fact needs observed choices before selection.','attention_kind':'engineering'}
    # Lever labels both protected-veteran and general-veteran choices "Veteran
    # status". Only the explicit general fact supports "not a veteran"; a
    # protected-veteran No alone must never establish that broader fact.
    if normalize_question(field['label'])=='veteran status':
        veteran=approved('demographic_veteran')
        if veteran and veteran.response=='No':
            matches=[o for o in options if normalize_question(o) in {'i am not a veteran','not a veteran','i am not a u s veteran','i am not a us veteran'}]
            if len(matches)==1:return result(veteran,matches[0])
    policy=approved('optional_demographic_disclosure')
    if policy and policy.response==OPTIONAL_DEMOGRAPHIC_POLICY and not field.get('required',False):
        decline={'prefer not to disclose','prefer not to answer','i do not wish to answer','decline to self identify','i don t wish to answer'}
        matches=[o for o in options if normalize_question(o) in decline]
        if len(matches)==1:return result(policy,matches[0],preference=True)
    return {'classification':'Needs Attention','reason':'No unambiguous approved demographic option; leave optional fields blank. Required or compound material questions need attention.'}


def resolve_answer(field, profile, answers, application_id, *, ai_restricted=False, explicit_ids=(), job=None):
    """Return an approved response only for a reliable, supported equivalence."""
    label=field['label'];kind=field['type'];meaning=question_meaning(label)
    if meaning=='visa_sponsorship_employer':
        from .semantic_answers import employer_sponsorship_is_us
        meaning='visa_sponsorship_us' if employer_sponsorship_is_us(label,job) else None
    elif meaning in {'visa_sponsorship_job_country','visa_sponsorship_us'}:
        from .semantic_answers import job_country_is_us,semantic_meaning
        if meaning=='visa_sponsorship_job_country' or (job and semantic_meaning(label)=='visa_sponsorship_job_country'):
            meaning='visa_sponsorship_us' if job_country_is_us(job) else None
    if field.get('group_label') or kind not in {'text','textarea','number','combobox','select-one','email','tel','url','checkbox'}:return None
    if kind=='checkbox' and meaning!='recruiting_text_application':return None
    if (meaning or '').startswith('demographic_') or normalize_question(label) in {'gender','gender identity','sexual orientation','how would you describe your gender identity'}:
        return demographic_answer(field,profile,answers,application_id,meaning or 'unapproved_demographic')
    if meaning=='recruiting_text_application':
        entries=[a for a in answers if a.applicant_id==profile.id and a.meaning in {meaning,exact_meaning(label)}
                 and a.scope_application_id in {'',application_id} and a.status=='APPROVED' and a.auto_reuse]
        entries=[a for a in entries if a.scope_application_id==application_id] or entries
        entries=[a for a in entries if a.meaning==exact_meaning(label)] or entries
        if len(entries)==1 and entries[0].response in {'Yes','No'}:
            a=entries[0]
            return {'classification':'Verified','source':'explicit approved application-related text preference',
                    'source_type':'preference','value':a.response=='Yes' if kind=='checkbox' else a.response,
                    'approved_application_text_consent':True,'answer_id':a.id,'answer_revision':a.revision}
    if review_only(label):
        # An explicit rejection of this exact recruiting-text consent does not
        # grant consent, and must not be confused with accepting a waiver.
        if re.search(r'\bconsent\b', label, re.I) and re.search(r'\btexts?\b', label, re.I):
            declined = [a for a in answers if a.applicant_id == profile.id
                        and a.meaning == exact_meaning(label) and a.scope_application_id in {'', application_id}
                        and a.status == 'APPROVED' and a.auto_reuse and a.response == 'No']
            scoped = [a for a in declined if a.scope_application_id == application_id]
            declined = scoped or declined
            if len(declined) == 1:
                entry = declined[0]
                return {'classification': 'Verified', 'source': 'explicit approved recruiting-text decline',
                        'value': 'No', 'answer_id': entry.id, 'answer_revision': entry.revision}
        return {'classification':'Needs Attention','reason':'Sensitive or binding question requires direct review; no consent was inferred.'}
    legal=restriction_question(label)
    if legal:return restriction_answer(field,profile,answers,application_id,legal,explicit_ids)
    specific_travel=any(a.applicant_id==profile.id and a.scope_application_id==application_id and a.meaning==exact_meaning(label)
                        and a.status=='APPROVED' and (a.auto_reuse or a.id in explicit_ids) for a in answers)
    if re.search(r'\btravel\b',label,re.I) and not specific_travel:
        return {'classification':'Needs Attention','reason':'Business travel is case by case; approve the specific commitment manually.'}
    if ai_restricted and re.search(r'\bAI\b|artificial intelligence|ChatGPT',label,re.I):
        return {'classification':'Needs Attention','reason':'Employer AI policy may be restrictive; review the actual policy before answering.'}
    numeric=(kind=='number' or field.get('inputmode') in {'numeric','decimal'} or
             bool(re.search(r'\\d|\[0-9\]',field.get('pattern',''))) or
             bool(re.search(r'numeric|number only|digits only|amount in (?:usd|dollars)',label,re.I)))
    if meaning=='salary':
        # Job-scoped approved amounts take priority even on free-text controls.
        meaning='salary_numeric' if numeric or any(a.meaning=='salary_numeric' and a.scope_application_id==application_id for a in answers) else 'salary_text'
    if meaning=='ai_materials_text':
        detailed=bool(re.search(r'\bdetail(?:ed)?\b|in depth',label,re.I))
        meaning='ai_materials_detailed' if detailed else 'ai_materials_short'
    lookup='notice_period' if meaning=='immediate_start' else meaning
    candidates=[a for a in answers if a.applicant_id==profile.id and a.meaning in {lookup,exact_meaning(label)}
                and a.scope_application_id in {'',application_id}]
    scoped=[a for a in candidates if a.scope_application_id==application_id]
    candidates=scoped or candidates
    # An explicitly approved exact question wins over a general meaning.
    exact=[a for a in candidates if a.meaning==exact_meaning(label)]
    candidates=exact or candidates
    if not candidates:
        from .semantic_answers import contextual_answer
        return contextual_answer(field,profile,meaning,job)
    if len(candidates)!=1:return {'classification':'Needs Attention','reason':'Approved answer records conflict or are ambiguous; no response selected.'}
    entry=candidates[0]
    explicit=entry.id in explicit_ids and normalize_question(entry.question)==normalize_question(label)
    if entry.status!='APPROVED' or (not entry.auto_reuse and not explicit):return None
    value=entry.response
    if meaning in {'ai_materials_short','ai_materials_detailed'}:
        boolean=[a for a in answers if a.applicant_id==profile.id and a.meaning=='ai_materials_boolean'
                 and a.status=='APPROVED' and a.scope_application_id in {'',application_id}]
        scoped_boolean=[a for a in boolean if a.scope_application_id==application_id]
        if any(a.response!='Yes' for a in (scoped_boolean or boolean)):
            return {'classification':'Needs Attention','reason':'Saved AI-disclosure formats conflict; review and correct the approved answers.'}
    if meaning=='onsite_five_days' and not entry.scope_application_id:
        from .qualification_policy import location_rank
        if job is None or job.workplace not in {'Hybrid','OnSite'} or location_rank(job,profile.search_preferences,profile.location)[1]:
            return {'classification':'Needs Attention','reason':'Onsite willingness requires a verified approved work location; no location commitment was inferred.'}
    if meaning=='immediate_start':
        if entry.response_kind!='text' or normalize_question(value) not in {'two weeks','two weeks after accepting an offer'}:return None
        value='No'
    elif meaning=='notice_period' and numeric:
        if not re.search(r'weeks',label,re.I) or normalize_question(value) not in {'two weeks','two weeks after accepting an offer'}:return None
        value='2'
    elif meaning and meaning.startswith('hands_on.') and numeric:
        if value!='No' or not re.search(r'years.*hands.on',label,re.I):return None
        value='0'
    elif numeric and entry.response_kind!='number':return None
    if meaning=='relocation_consider' and (kind in {'combobox','select-one'} or re.match(r'are you',normalize_question(label))):
        return {'classification':'Needs Attention','reason':'Relocation is conditional on an approved market and the actual offer; do not assert a binding commitment.'}
    maximum=field.get('maxlength')
    if maximum and maximum>0 and len(value)>maximum:
        return {'classification':'Needs Attention','reason':'The approved response exceeds this field limit; review wording instead of truncating it.'}
    return {'classification':'Verified','source':'approved Answer Bank','value':value,
            'answer_id':entry.id,'answer_revision':entry.revision,'meaning':entry.meaning}
