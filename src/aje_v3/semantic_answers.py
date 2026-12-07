"""Bounded semantic equivalences grounded in approved records, never fuzzy guesses.

Unknown clauses retain their meaning: all patterns match the whole question.
No model, employer-name aliases, or inferred legal/demographic/tenure facts.
"""
import re
from urllib.parse import urlsplit


def normalized(text):
    return ' '.join(re.sub(r'[^a-z0-9]+',' ',text.casefold()).split())


PROFILE_FIELDS={'current_employer','recent_employer','current_title','recent_title',
                'education_school','education_degree','education_major','education_year'}
EDUCATION_SCHOOLS={'thomas edison state college':'thomas edison state university'}
SCIENCE_DEGREES={'bachelor of science b s','bachelor of science','b s','bs'}


def semantic_meaning(question):
    q=normalized(question)
    # Cosmetic requests do not add material scope. Do not strip arbitrary text
    # in parentheses, trailing clauses, consent, or qualifications.
    q=re.sub(r'^please (?:provide|enter|state) (?:the )?(?:name of )?','',q)
    patterns={
        'current_employer':[
            r'(?:your )?current (?:company|employer)',
            r'(?:what is|who is|what s) (?:the name of )?your current (?:company|employer)(?: name)?'],
        'recent_employer':[
            r'(?:your )?(?:most recent|last) (?:company|employer)',
            r'(?:your )?current or (?:most recent|last) (?:company|employer)',
            r'(?:what is|who is) (?:the name of )?your (?:current or )?(?:most recent|last) (?:company|employer)(?: name)?'],
        'current_title':[r'(?:what is )?(?:your )?current (?:job |position )?title'],
        'recent_title':[r'(?:what is|what was)? ?(?:your )?(?:most recent|last) (?:job |position )?title'],
        'education_school':[
            r'(?:your )?(?:school|college|university)(?: name| attended)?', r'(?:educational|academic) institution(?: name)?',
            r'(?:which|what) (?:university|college|school) did you (?:attend|graduate from)',
            r'where did you (?:go to (?:college|university)|earn your degree)'],
        'education_degree':[r'(?:your )?degree(?: (?:type|earned))?',r'(?:what )?degree did you earn'],
        'education_major':[r'(?:your )?(?:major|discipline|field of study)',r'(?:what is|what was) your (?:major|field of study)'],
        'education_year':[r'graduation year',r'year (?:of graduation|graduated)',r'(?:what year did you graduate)'],
        'discovery_source':[
            r'how did you (?:first )?(?:hear about|find|learn about|learn of|discover) (?:us|this (?:job|role|position|opportunity|opening))',
            r'where did you (?:first )?(?:hear about|find|learn about|discover) (?:us|this (?:job|role|position|opportunity))',
            r'(?:what is )?(?:the |your )?(?:application|recruitment|recruiting) source'],
        'demographic_gender':[r'what gender identity do you (?:most closely )?identify with',r'which gender (?:identity )?(?:best|most closely) describes you'],
        'demographic_transgender':[r'are you a person of transgender experience'],
        'demographic_sexual_orientation':[r'what sexual orientation do you (?:most closely )?identify with'],
        'demographic_disability':[r'do you (?:currently )?live with a disability(?: as outlined by the ada)?'],
        'demographic_veteran':[r'are you a veteran have you served in the military',r'have you served in the military'],
        'demographic_race_ethnicity':[
            r'(?:please )?select (?:up to (?:2|two) )?ethnicities that you (?:most closely )?identify with',
            r'what (?:race or ethnicity|race and ethnicity) do you (?:most closely )?identify with'],
    }
    for meaning,patterns_ in patterns.items():
        if any(re.fullmatch(p,q) for p in patterns_):return meaning
    # Keep employer-scoped sponsorship separate until the observed job supplies
    # the exact employer AND U.S. work geography. A U.S. fact is not global.
    sponsor=(r'(?:do you (?:now or will you in the future )?|will you (?:now or (?:at any time )?in the future )?)'
             r'(?:need|require) (?:immigration |employment visa |visa )?sponsorship(?: for employment visa status)?')
    if re.fullmatch(sponsor+r'(?: now or in the future)?(?: to work in (?:the )?(?:united states(?: of america)?|u s|us|usa))',q):
        return 'visa_sponsorship_us'
    if re.fullmatch(sponsor+r'(?: now or in the future)? to work (?:at|for) .+',q):return 'visa_sponsorship_employer'
    if re.fullmatch(sponsor+r'(?: now or in the future)?',q):return 'visa_sponsorship_job_country'
    return None


def job_value(job,key,default=None):
    return job.get(key,default) if isinstance(job,dict) else getattr(job,key,default)


def employer_sponsorship_is_us(question,job):
    if not job:return False
    q=normalized(question);company=normalized(job_value(job,'company',''))
    tail=re.search(r' to work (?:at|for) (.+)$',q)
    if not tail or not company or tail[1]!=company:return False
    return job_country_is_us(job)


def job_country_is_us(job):
    countries={normalized(x) for x in job_value(job,'countries',[])}
    us={'us','u s','usa','united states','united states of america'}
    # Multiple/global locations are deliberately not collapsed into U.S. scope.
    if countries:return bool(countries) and countries<=us
    places=[job_value(job,'location',''),*job_value(job,'locations',[])]
    return bool(places) and any(p.strip() for p in places) and all(
        not p.strip() or re.fullmatch(r'(?:remote )?(?:united states(?: of america)?|us|u s|usa)(?: remote)?',normalized(p)) for p in places)


def _employer(profile,meaning):
    roles=profile.roles
    if not roles:return None
    ongoing=[r for r in roles if re.search(r'\b(?:present|current)\s*$',r.dates,re.I)]
    if ongoing:
        identities={(r.employer,r.title if meaning.endswith('_title') else '') for r in ongoing}
        return ongoing[0] if len(identities)==1 else None
    if meaning in {'current_employer','current_title'}:return None
    # Role order is not evidence of recency. Only unambiguous dated end points.
    dated=[]
    for role in roles:
        end=re.search(r'(\d{4})\s*$',role.dates)
        if not end:return None
        dated.append((int(end[1]),role))
    newest=max(year for year,_ in dated)
    recent=[r for year,r in dated if year==newest]
    identities={(r.employer,r.title if meaning.endswith('_title') else '') for r in recent}
    return recent[0] if len(identities)==1 else None


def contextual_answer(field,profile,meaning,job):
    """Return only a literal value supported by profile or recorded discovery."""
    if meaning not in PROFILE_FIELDS|{'discovery_source'}:return None
    if meaning in PROFILE_FIELDS and profile_field_meaning(field)!=meaning:return None
    def attention(reason):return {'classification':'Needs Attention','reason':reason,'attention_kind':'applicant'}
    if meaning.startswith('education_'):
        records={(e.school,e.degree,e.year) for e in profile.education}
        if len(records)!=1:return attention('The approved education record does not identify a unique credential.')
        school,degree,year=next(iter(records));label=field['label'];part,sep,major=degree.partition(' in ')
        degree_only=normalized(label) in {'degree type','type of degree'} or field['type'] in {'combobox','select-one'}
        value={'education_school':school,'education_degree':part if degree_only else degree,
               'education_major':major if sep else '', 'education_year':year if re.fullmatch(r'\d{4}',year) else ''}[meaning]
        if not value:return attention('The approved education record does not establish this detail.')
        source='approved profile education';evidence={'type':'profile_education','school':school,'degree':degree,'year':year}
    elif meaning in {'current_employer','recent_employer','current_title','recent_title'}:
        role=_employer(profile,meaning)
        if not role:return attention('Approved employment dates do not identify one '+meaning.replace('_',' ')+'.')
        value=role.title if meaning.endswith('_title') else role.employer
        source='approved profile employment';evidence={'type':'profile_role','employer':role.employer,'dates':role.dates}
    else:
        provider=job_value(job,'source','');url=job_value(job,'job_url','');source_id=job_value(job,'source_id','')
        providers={'greenhouse':'Greenhouse','lever':'Lever','ashby':'Ashby','himalayas':'Himalayas','remotive':'Remotive','remoteok':'Remote OK'}
        parsed=urlsplit(url)
        if provider not in providers or not source_id or parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            return attention('No verified discovery-source record for this application; no referral was invented.')
        value='Online job search — '+providers[provider]+' job posting'
        source='recorded application discovery source';evidence={'type':'job_source','provider':provider,'source_id':source_id}
    kind=field['type']
    if kind not in {'text','textarea','combobox','select-one'} and not (kind=='number' and meaning=='education_year'):
        return attention('Supported fact does not fit this field type.')
    options=[o['label'].strip() for o in field.get('options',[])]
    if kind in {'combobox','select-one'} and options:
        matches=[o for o in options if normalized(o)==normalized(value)]
        if not matches and meaning=='education_school':
            name=lambda text:EDUCATION_SCHOOLS.get(normalized(text),normalized(text))
            matches=[o for o in options if name(o)==name(value)]
        if not matches and meaning=='education_degree' and normalized(value) in SCIENCE_DEGREES:
            matches=[o for o in options if normalized(o) in SCIENCE_DEGREES]
        if meaning=='discovery_source' and not matches:
            # Priority is explicit; never choose employee referral/LinkedIn/etc.
            choices=['online job search','online job posting','online job board']
            if job_value(job,'source') in {'greenhouse','lever','ashby'}:choices+=['company career site','company careers page','career site','company website']
            choices+=['other']
            matches=next(([o for o in options if normalized(o)==choice] for choice in choices if any(normalized(o)==choice for o in options)),[])
        if len(matches)!=1:return {'classification':'Needs Attention','reason':'Supported fact has no unique matching field option.','attention_kind':'engineering'}
        value=matches[0]
    elif kind in {'combobox','select-one'}:
        if not (kind=='combobox' and meaning in {'education_school','education_degree','education_major'}):
            return {'classification':'Needs Attention','reason':'Supported fact needs observed choices before selection.','attention_kind':'engineering'}
    if (field.get('maxlength') or 0)>0 and len(value)>field['maxlength']:return {'classification':'Needs Attention','reason':'Supported fact exceeds the field limit; no truncation.','attention_kind':'engineering'}
    return {'classification':'Verified','source':source,'source_type':'approved_profile' if meaning!='discovery_source' else 'recorded_source',
            'value':value,'meaning':meaning,'evidence':[evidence]}


def profile_field_meaning(field):
    label=field['label'];meaning=semantic_meaning(label)
    group=normalized(field.get('group_label') or field.get('context_label') or '')
    education={'education','education history'}
    employment={'employment','employment history','work experience'}
    if group and group not in education|employment:return None
    native=field.get('native_name','')
    if (meaning or '').startswith('education_') and field.get('education_sections',1)>1:return None
    if not meaning and normalized(label)=='end date year' and (group in education or
        re.match(r'educations?(?:_|\[|\.|-)',native,re.I)) and field.get('education_sections',1)==1:
        return 'education_year'
    if meaning in PROFILE_FIELDS and (group in employment and meaning.startswith('education_') or
        group in education and not meaning.startswith('education_')):return None
    return meaning if meaning in PROFILE_FIELDS else None


def school_identity(text):
    name=normalized(text)
    return EDUCATION_SCHOOLS.get(name,name)
