"""Bounded narrative attribution checks over existing cited Fact records.

This is a factual gate, not a prose score or a general entailment engine.
Explicit ownership boundaries matter; paragraph-level co-occurrence does not.
"""
import re

from .models import Issue
from .qualification import SKILLS, evidence_skills


PERSONAL = (r"\bindependently(?=\s*,)|"
            r"\boutside (?:of )?(?:my )?(?:employment|professional work|work)\b|"
            r"\b(?:personal|independent)(?:[ -]+[\w-]+){0,3}[ -]+(?:projects?|work|platform|development)\b")
FUTURE = r"\bI\s+(?:would|could|can|hope to|want to)\s+(?:bring|apply|contribute|support|help)\b"
BLEND = r"\b(?:combin\w*|blend\w*|complement\w*|alongside|together with)\b"


def _has(text, phrase):
    return bool(phrase) and bool(re.search(r"(?<!\w)"+re.escape(phrase)+r"(?!\w)", text, re.I))


def _support(facts):
    completed, ongoing = evidence_skills(facts)
    # Existing status gates still require explicit in-progress wording.
    support=set(completed) | set(ongoing)
    for fact in facts:
        if fact.status=='planned':continue
        for line in fact.text.splitlines():
            match=re.search(r'\blanguage[- ]models?\b',line,re.I)
            if match and not re.search(r'\b(?:not|no|never|planned|future|learn)\b',line[:match.start()],re.I):
                support.add('LLMs')
    return support


def attribution_issues(text, evidence, all_facts, profile, metric_values, *, employer=None, personal_project=None):
    """Check explicit scopes against their own evidence, retaining source IDs in findings.

    Unknown wording/implicit scope is REVIEW, not an invented certainty. Existing
    citation, status, metric and technology gates remain independently active.
    """
    issues = []
    known = sorted({f.employer for f in all_facts if not f.personal} |
                   {role.employer for role in profile.roles}, key=len, reverse=True)
    markers = [(m.start(), m.end(), 'personal', None) for m in re.finditer(PERSONAL, text, re.I)]
    markers += [(m.start(), m.end(), 'future', None) for m in re.finditer(FUTURE, text, re.I)]
    for name in known:
        for m in re.finditer(r"(?<!\w)"+re.escape(name)+r"(?!\w)", text, re.I):
            # A named employer alone is not proof that nearby work happened there.
            prefix = text[max(0,m.start()-35):m.start()]
            possessive = re.match(r"['\u2019](?:s\b|(?=\W|$))", text[m.end():])
            named_work=re.match(r"\s+(?:work|experience|role|background)\b",text[m.end():],re.I)
            if re.search(r"\b(?:at|for|with|within|from)\s+$", prefix, re.I) or possessive or named_work:
                clause_start=max([0]+[b.end() for b in re.finditer(r'[.!?;]\s+',text[:m.start()])])
                prior_scope=any(clause_start<=x[0]<m.start() for x in markers)
                prior_owner=any(_has(text[clause_start:m.start()],other) for other in known if other!=name)
                anchor=m.start() if prior_scope or prior_owner else clause_start
                markers.append((anchor,m.end(),'employer',name))
    markers.sort(key=lambda m:(m[0],m[1]))
    union = _support(evidence)
    patterns = {**SKILLS, 'LLMs': SKILLS['LLMs']+r"|\blanguage[- ]models?\b"}
    # Names come from approved metadata, including common shortened family names.
    projects = []
    for fact in all_facts:
        if not fact.personal:continue
        family = fact.project.split(' / ',1)[0]
        aliases = {family, re.sub(r'\s+(?:Data )?Platform$', '', family, flags=re.I),
                   re.sub(r'Job Application', 'Job', family, flags=re.I)}
        versionless=re.sub(r'\s+V\d+$','',family,flags=re.I)
        aliases.update({versionless,re.sub(r'Job Application','Job',versionless,flags=re.I)})
        projects.extend((alias,fact) for alias in aliases if len(alias)>5)

    def flag(severity, detail, scoped):
        ids=', '.join(f.id for f in scoped) or 'none'
        issues.append(Issue(severity=severity, rule='ATTRIBUTION', quote=text,
            message=detail+f' Cited evidence for this scope: {ids}. Separate the employment and independent claims and cite the evidence belonging to each.'))

    # Boundaries inside sentences/semicolon clauses can change the active owner.
    cuts = {0,len(text)} | {m.start() for m in re.finditer(r'(?<=[.!?;])\s+',text)} | {m[0] for m in markers}
    cuts=sorted(cuts)
    active=('employer',employer) if employer else ('personal',None) if personal_project else (None,None)
    if not markers and all(f.personal for f in evidence):active=('personal',None)
    explicit=bool(employer or personal_project or (not markers and all(f.personal for f in evidence)))
    has_personal_boundary=any(m[2]=='personal' for m in markers)
    for start,end in zip(cuts,cuts[1:]):
        segment=text[start:end]
        boundary=[m for m in markers if m[0]==start]
        if boundary:
            _,_,kind,name=boundary[-1];active=(kind,name);explicit=True
        elif start and re.match(r'\s',segment):
            # Carry an employer across sentences, but don't call a vague new
            # sentence a definite false statement without a continuation cue.
            explicit=bool(re.match(r'\s*(?:I also|We also|In that role|As part of (?:that|my) role)\b',segment,re.I))
        kind,name=active
        if kind not in {'employer','personal'}:continue
        scoped=[f for f in evidence if (f.personal if kind=='personal' else not f.personal and f.employer.casefold()==name.casefold())]
        if kind=='personal':
            named_families={f.project.split(' / ',1)[0] for alias,f in projects if _has(segment,alias)}
            if personal_project:named_families={personal_project.split(' / ',1)[0]}
            if len(named_families)==1:
                scoped=[f for f in scoped if f.project.split(' / ',1)[0] in named_families]
        for finding in technical_ownership_issues(segment,scoped):
            issues.append(finding.model_copy(update={'quote':text}))
        support=_support(scoped)
        misplaced=[]
        for capability,pattern in patterns.items():
            mentions=[m for m in re.finditer(pattern,segment,re.I) if not re.search(
                r"\b(?:not|never|no|didn't)\s+(?:[\w-]+\s+){0,4}$",segment[max(0,m.start()-55):m.start()],re.I)]
            if mentions and capability not in support:
                # Absent union support is handled by the existing technology
                # gates; LLM wording variants are recognized here as well.
                if capability in union or (capability=='LLMs' and any(f.personal for f in evidence)):
                    misplaced.append(capability)
        for alias,fact in projects:
            if kind=='employer' and _has(segment,alias) and not any(
                    f.project==fact.project or f.project.split(' / ',1)[0]==fact.project.split(' / ',1)[0] for f in scoped):
                misplaced.append('personal project '+alias)
        other=[f for f in evidence if f not in scoped]
        borrowed_metrics=(metric_values(segment)-metric_values('\n'.join(f.text for f in scoped))) & metric_values('\n'.join(f.text for f in other))
        if borrowed_metrics:misplaced.append('metric from another source')
        if misplaced:
            blend=bool(re.search(BLEND,segment,re.I)) and not re.search(r'\b(?:I|we)\s+(?:combined|blended)\b',segment,re.I)
            ambiguity=blend or not explicit
            owner='independent work' if kind=='personal' else name
            flag('REVIEW' if ambiguity else 'HARD_FAIL',
                 ('Ambiguous ownership of ' if ambiguity else 'Work attributed to '+owner+' lacks that source\'s support for ')+
                 ', '.join(sorted(set(misplaced)))+(' near '+owner+'.' if ambiguity else '.'),scoped)
    # Even shared SQL/Python vocabulary cannot establish an arbitrary mixed-source
    # accomplishment. Flag unresolved blends, never reject the whole paragraph
    # merely because it contains an employer and personal technology.
    if any(f.personal for f in evidence) and any(not f.personal for f in evidence) and not has_personal_boundary:
        if any(m[2]=='employer' for m in markers) and not issues and re.search(BLEND,text,re.I):
            flag('REVIEW','Mixed employment and personal citations do not clearly locate each accomplishment.',evidence)
    return issues


def technical_ownership_issues(text, evidence):
    """Reject explicit total-manual-code/production claims unsupported by personal facts.

    Built/designed/directed/tested are not banned and do not require repeating an
    assistance disclaimer in every sentence. The evidence determines the scope.
    """
    personal=[f for f in evidence if f.personal]
    if not personal:return []
    source='\n'.join(f.text for f in personal)
    assisted=bool(re.search(r'AI.assisted|(?:ChatGPT|Codex).assisted|assisted.{0,25}implementation',source,re.I))
    manual=re.search(r'\b(?:I (?:personally |manually |independently )?(?:wrote|coded|implemented) (?:all|every|the entire)\b[^.!?;]{0,50}\b(?:code|line|system)|(?:single.handedly|without (?:AI |any )?assistance)\b[^.!?;]{0,40}\b(?:coded|wrote|implemented)|(?:coded|wrote|implemented)\b[^.!?;]{0,45}\bwithout (?:AI |any )?assistance)',text,re.I)
    issues=[]
    if assisted and manual:
        issues.append(Issue(severity='HARD_FAIL',rule='TECHNICAL_OWNERSHIP',quote=text,
            message='An explicit all-code/without-assistance implementation claim conflicts with the cited AI-assisted personal-project ownership. State the supported architectural, direction, testing and implementation scope.'))
    production=r'\b(?:deployed|operated|shipped|ran|built|developed|implemented)\s+(?:(?:a|an|the|my|local|AI|LLMs?|models?|systems?|in|to|into)\s+){0,5}production\b'
    for match in re.finditer(production,text,re.I):
        before=text[max(0,match.start()-35):match.start()]
        if re.search(r'\b(?:not|never|no|would|could|to)\b',before,re.I):continue
        # Only affirmative, implemented source lines establish production work.
        supported=any(re.search(production,line,re.I) and not re.search(r'\b(?:not|never|no|planned|future|goal)\b',line,re.I)
                      for f in evidence if f.status=='completed' for line in f.text.splitlines())
        if not supported:
            issues.append(Issue(severity='HARD_FAIL',rule='TECHNICAL_OWNERSHIP',quote=text,
                message='The cited local/personal implementation does not establish the claimed production work. Cite approved affirmative production evidence or retain actual local scope.'))
    return issues
