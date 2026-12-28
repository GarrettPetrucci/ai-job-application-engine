"""Is a saved job title related to the user's career goals? Title only; says nothing about hiring chances.

Goals: data and analytics engineering, the AI roles added alongside them, and plausible neighbours.
'ambiguous' counts as related and is listed for review:

    python -m ai_job_engine.career_relevance --db <applications.sqlite3> --out <review.csv>
"""
import argparse
from collections import Counter
import csv
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit


def _any(*parts):
    return re.compile(r'\b(?:' + '|'.join(parts) + r')\b', re.I)


# Another trade that borrows data or AI words. Checked first.
OTHER_WORK = _any(
    r'account (?:executive|manager|director)', r'sales(?!force (?:data|developer|engineer))', r'business development',
    r'recruit(?:er|ing)', r'talent acquisition', r'attorney', r'counsel', r'paralegal', r'nurse', r'physician',
    r'therapist', r'clinician', r'designer', r'copywriter', r'content (?:writer|creator|strategist)',
    r'data entry', r'data cent(?:er|re)', r'annotat\w*', r'(?:ai|data) (?:trainer|tutor|labell?er|rater)',
    r'customer (?:success|support|service)', r'executive assistant', r'intern(?:ship)?')
CORE = _any(
    r'data (?:\w+ )?engineer(?:ing)?', r'analytics (?:\w+ )?engineer(?:ing)?', r'data[- ](?:platform|infrastructure|'
    r'warehous\w*|integration|pipelines?|architect\w*|developer|analyst|analytics|automation|model\w*|operations|'
    r'quality|governance|management)', r'engineer(?:ing)?,? (?:- )?(?:data|analytics)', r'etl', r'elt', r'sql',
    r'database (?:engineer|developer|administrator)', r'dba', r'business intelligence', r'bi (?:engineer|developer|'
    r'analyst|architect)', r'power ?bi', r'tableau', r'(?:analytics|reporting|insights) (?:analyst|developer|lead|'
    r'manager|consultant|specialist)', r'(?:ai|ml|llm|machine learning|artificial intelligence) (?:\w+ )?'
    r'(?:engineer(?:ing)?|developer)', r'applied ai', r'engineer(?:ing)?,? (?:- )?(?:ai|ml|machine learning)',
    r'mlops')
NEIGHBOUR = _any(
    r'data scien(?:ce|tist)', r'data', r'analytics', r'analyst', r'python', r'machine learning', r'ai', r'ml', r'llm',
    r'back[- ]?end', r'software (?:engineer|developer)', r'full[- ]?stack', r'forward[- ]deployed', r'platform engineer',
    r'automation (?:engineer|developer)', r'integrations? engineer', r'solutions? (?:engineer|architect)')
# Neighbouring words in a clearly different specialty.
OTHER_SPECIALTY = _any(
    r'front[- ]?end', r'ios', r'android', r'mobile', r'embedded', r'firmware', r'hardware', r'mechanical',
    r'electrical', r'network', r'security', r'qa', r'test', r'site reliability', r'game', r'marketing', r'product manager',
    r'program manager', r'project manager', r'accounting', r'tax', r'payroll', r'credit', r'compliance')


def relevance(title):
    """'related', 'ambiguous' (counted as related, worth a look) or 'unrelated'."""
    text = ' '.join(str(title or '').split())
    if OTHER_WORK.search(text):
        return 'unrelated'
    if CORE.search(text):
        return 'related'
    if NEIGHBOUR.search(text) and not OTHER_SPECIALTY.search(text):
        return 'ambiguous'
    return 'unrelated'


def _distinct(groups, jobs, locations):
    """Merge groups that hold the same employer, title and known location (one job reposted under new links)."""
    plain = lambda value: re.sub(r'\W+', '', str(value or '').casefold())
    merged, known = [], {}
    for members in groups.values():
        keys = {(plain(jobs[j]['company']), plain(jobs[j]['title']), plain(locations[j]))
                for j in members if plain(locations.get(j))}
        found = {known[k] for k in keys if k in known}
        target = min(found) if found else len(merged)
        if target == len(merged):
            merged.append(set())
        merged[target] |= set(members)
        for other in found - {target}:
            merged[target] |= merged[other]
            merged[other] = set()
        known = {k: target if v in found else v for k, v in known.items()} if len(found) > 1 else known
        known.update(dict.fromkeys(keys, target))
    return [members for members in merged if members]


SOURCE_NAMES = {'greenhouse': 'Greenhouse', 'lever': 'Lever', 'ashby': 'Ashby', 'himalayas': 'Himalayas', 'jobicy': 'Jobicy',
                'nyc': 'NYC Open Data', 'smartrecruiters': 'SmartRecruiters', 'workday': 'Workday', 'manual': 'Added by hand'}
SITES = (('linkedin.com', 'LinkedIn'), ('glassdoor.com', 'Glassdoor'), ('indeed.com', 'Indeed'),
         ('greenhouse.io', 'Greenhouse'), ('ashbyhq.com', 'Ashby'), ('lever.co', 'Lever'),
         ('smartrecruiters.com', 'SmartRecruiters'), ('myworkdayjobs.com', 'Workday'))


def site(url):
    """The job board or applicant system a web address belongs to, or ''."""
    host = (urlsplit(url or '').hostname or '').lower()
    return next((name for ending, name in SITES if host == ending or host.endswith('.' + ending)), '')


def found_on(source, url):
    """Where a job was discovered. A new source shows up under its own name without any change here."""
    board = site(url)
    if board in ('LinkedIn', 'Glassdoor', 'Indeed'):
        return board
    return SOURCE_NAMES.get(source) or (str(source).replace('_', ' ').title() if source else 'Added by hand')


def tally(names):
    """[[name, count]], biggest first."""
    return [[name, count] for name, count in sorted(Counter(names).items(), key=lambda item: (-item[1], item[0]))]


def applied_from(confirmed, jobs, sources):
    """One name per confirmed application: LinkedIn/Glassdoor/Indeed if found there, else where the form was."""
    names = []
    for job_id, destination in confirmed:
        url = jobs[job_id]['url'] if job_id in jobs else ''
        board = found_on(sources.get(job_id), url)
        names.append(board if board in ('LinkedIn', 'Glassdoor', 'Indeed')
                     else site(destination) or ('Company websites' if destination else site(url) or 'Company websites'))
    return tally(names)


def counts(groups, jobs, locations=None, sources=None, closed=(), live=(), applied=()):
    """Distinct jobs split into related and not; the two always add up to the total."""
    result = {'total': 0, 'related': 0, 'unrelated': 0, 'ambiguous': 0, 'expired': 0}
    names = []
    for members in _distinct(groups, jobs, locations or {}):
        # Gone from the employer's board before anything was sent: counted only as expired.
        if (any(j in closed for j in members) and not any(j in live for j in members)
                and not any(j in applied for j in members)):
            result['expired'] += 1
            continue
        found = {relevance(jobs[j]['title']) for j in members}
        result['total'] += 1
        result['related' if found & {'related', 'ambiguous'} else 'unrelated'] += 1
        result['ambiguous'] += 'related' not in found and 'ambiguous' in found
        if sources is not None:
            first = min(members, key=lambda j: (str(jobs[j]['created_at']), str(j)))
            names.append(found_on(sources.get(first), jobs[first]['url']))
    if sources is not None:
        result['sources'] = tally(names)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--db', required=True)
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    conn = sqlite3.connect(Path(args.db).resolve().as_uri() + '?mode=ro', uri=True)
    try:
        rows = conn.execute('SELECT title,company,url FROM jobs ORDER BY title,company').fetchall()
    finally:
        conn.close()
    with open(args.out, 'w', encoding='utf-8-sig', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(('relevance', 'title', 'company', 'url'))
        writer.writerows(('ambiguous', *row) for row in rows if relevance(row[0]) == 'ambiguous')
    print({kind: sum(relevance(r[0]) == kind for r in rows) for kind in ('related', 'ambiguous', 'unrelated')})
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
