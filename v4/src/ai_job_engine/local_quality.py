"""Local preparation and checking before Claude writes or reviews an application.

    python -m ai_job_engine.local_quality packet  --posting Posting.txt --bank bank.md --cache DIR
    python -m ai_job_engine.local_quality lint    --kind answer --text answer.txt --bank bank.md
    python -m ai_job_engine.local_quality semantic --question "..." --text answer.txt
    python -m ai_job_engine.local_quality outcomes tracker.csv

Reads files only. Findings are advice: the Quality Reviewer keeps the final judgment."""
import argparse
from contextlib import contextmanager
import csv
from datetime import date
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from urllib.request import Request, urlopen

VERSION = '7'
ENDPOINT = 'http://127.0.0.1:11434'
MODEL = os.environ.get('AIJE_LOCAL_MODEL', 'qwen3.5:9b')
EMBED = 'qwen3-embedding:0.6b'
CHECK_MODEL = os.environ.get('AIJE_LOCAL_CHECK_MODEL', 'qwen2.5:14b-instruct-q4_K_M')   # better judge of wording
# Bank sections that are not evidence: unapproved drafts and index text.
NOT_EVIDENCE = ('reusable application answers', 'high-level project index')


# ---------------------------------------------------------------- local model

@contextmanager
def one_at_a_time(cache, *, wait=600):
    """One local inference job at a time, across processes."""
    path = Path(cache) / 'ollama.lock'
    path.parent.mkdir(parents=True, exist_ok=True)
    end = time.monotonic() + wait
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL))
            break
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > 900:   # left behind by a stopped run
                    path.unlink()
                    continue
            except OSError:
                pass
            if time.monotonic() > end:
                raise TimeoutError('Another local model job is still running.')
            time.sleep(2)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def _post(route, payload):
    request = Request(ENDPOINT + route, json.dumps(payload).encode(), {'Content-Type': 'application/json'})
    with urlopen(request, timeout=600) as response:
        return json.load(response)


def ask(prompt, schema, *, post=_post, model=None):
    result = post('/api/generate', {'model': model or MODEL, 'prompt': prompt, 'format': schema, 'stream': False,
                                    'think': False, 'keep_alive': '5m',
                                    'options': {'temperature': 0, 'num_ctx': 16384, 'num_predict': 3000}})
    return json.loads(result['response'])


def embed(texts, *, post=_post):
    vectors = []
    for start in range(0, len(texts), 32):
        vectors += post('/api/embed', {'model': EMBED, 'input': texts[start:start + 32], 'truncate': True,
                                       'keep_alive': '5m'})['embeddings']
    return vectors


# ---------------------------------------------------------------- evidence

def sections(bank):
    """Bank headings as evidence units. An ID stays the same while its heading path does."""
    found, parent, child, lines = [], '', '', []

    def keep():
        body = '\n'.join(lines).strip()
        title = f'{parent} / {child}' if child else parent
        if parent and body and not parent.lower().startswith(NOT_EVIDENCE):
            found.append({'id': 'E-' + hashlib.sha256(title.encode()).hexdigest()[:6], 'title': title, 'text': body})

    for line in bank.splitlines():
        match = re.match(r'(#{1,3}) +(.*)', line)
        if match:
            keep()
            if len(match[1]) < 3:
                parent, child = match[2].strip(), ''
            else:
                child = match[2].strip()
            lines = []
        else:
            lines.append(line)
    keep()
    whole = {}
    for unit in found:
        whole.setdefault(unit['title'].split(' / ')[0], []).append(unit)
    units = []
    for name, parts in whole.items():
        if sum(len(u['text']) for u in parts) <= 4000:
            units.append({'id': 'E-' + hashlib.sha256(name.encode()).hexdigest()[:6], 'title': name,
                          'text': '\n'.join(u['text'] for u in parts)})
        else:
            units += parts
    return units


def limits(bank):
    """The 'Notes and Limits' text travels with every packet."""
    return '\n'.join(s['text'] for s in sections(bank) if s['title'].lower().startswith('notes and limits'))


def _plain(text):
    return ' '.join(re.sub(r'[^a-z0-9+#]+', ' ', text.lower()).split())


def posting_facts(posting):
    """What can be read reliably without a model. Blank means the posting does not say it plainly."""
    title = next((line.strip() for line in posting.splitlines()[1:3] if line.strip()), '')
    salary = re.search(r'\$\s?\d{2,3}(?:,\d{3}|\s?[kK])\s*(?:-|–|—|to)\s*\$?\s?\d{2,3}(?:,\d{3}|\s?[kK])', posting)
    years = re.findall(r'(\d{1,2})\s*(?:\+|[-–—]\s*\d{1,2}\+?)?\s*years', posting, re.I)
    level = re.search(r'\b(intern|junior|senior|staff|principal|lead|manager|director)\b', title, re.I)
    arrangement = [w for w in ('remote', 'hybrid', 'on-site', 'onsite') if re.search(rf'\b{w}\b', posting, re.I)]
    excluded = [line.strip()[:240] for line in re.split(r'(?<=[.])\s+(?=[A-Z])|\n', posting)
                if re.search(r'\b(except|excluding|not (?:able|eligible) to hire|must (?:be located|reside))\b', line, re.I)
                and re.search(r'\b(remote|residing|reside|located|candidates)\b', line, re.I)]
    return {'title': title, 'seniority': level[1].title() if level else '', 'salary': salary[0] if salary else '',
            'years': min(map(int, years)) if years else None, 'arrangement': arrangement,
            'location_limits': excluded[:3]}


QUESTION_TYPES = (
    ('consent', r'\b(consent|certify|acknowledge|agree|by (?:clicking|submitting))\b'),
    ('eligibility', r'\b(authori[sz]ed|sponsorship|relocat|located|commutable|on-?site|days a week|non-?compete|restrictive|clearance|start date|salary|notice)\b'),
    ('motivation', r'\b(why|interest(?:ed|s)? (?:in|you)|resonate|excites|draws you)\b'),
    ('behavioral', r'\b(tell us about|describe a (?:time|situation|challenge)|example of|walk us through)\b'),
    ('technical', r'\b(sql|python|pipeline|model|architect|design|built|tool|language|experience with|how (?:do|would) you)\b'),
)


def question_type(question):
    return next((name for name, pattern in QUESTION_TYPES if re.search(pattern, question, re.I)), 'experience')


REQUIREMENTS = {'type': 'object', 'required': ['requirements'], 'properties': {'requirements': {
    'type': 'array', 'items': {'type': 'object', 'required': ['text', 'quote', 'level'], 'properties': {
        'text': {'type': 'string'}, 'quote': {'type': 'string'},
        'level': {'type': 'string', 'enum': ['required', 'preferred']}}}}}}


def requirements(posting, *, post=_post):
    """Only requirements whose quote really is in the posting are kept."""
    found = ask('List the candidate requirements in this job posting: skills, tools, experience and '
                'qualifications, at most 14. "quote" is the exact words copied from the posting. "level" is '
                '"preferred" only when the posting says preferred, bonus, nice to have or plus. Skip benefits, '
                'pay and company description.\n\nPOSTING:\n' + posting[:14000], REQUIREMENTS, post=post)
    body = _plain(posting)
    return [r for r in found['requirements'] if _plain(r['quote']) and _plain(r['quote']) in body]


def _cosine(a, b):
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return sum(x * y for x, y in zip(a, b)) / norm if norm else 0.0


PAID = ('Northwind', 'Harbor')   # employer names that start paid-work Bank headings
def rank(needs, units, *, post=_post, per_need=4):
    """For each requirement, the IDs of the closest evidence sections; then all sections by total weight."""
    vectors = embed([u['title'] + '\n' + u['text'][:3000] for u in units] + needs, post=post)
    have, want = vectors[:len(units)], vectors[len(units):]
    picks, weight = [], {}
    for need, vector in zip(needs, want):
        words = set(_plain(need).split())
        # Paid work outranks a personal project of similar relevance.
        scored = sorted(((_cosine(vector, v) + 0.005 * min(10, len(words & set(_plain(u['text']).split())))
                          + 0.08 * u['title'].startswith(PAID), u['id'])
                         for u, v in zip(units, have)), reverse=True)[:per_need]
        picks.append([i for _, i in scored])
        for place, (_, key) in enumerate(scored):
            weight[key] = weight.get(key, 0) + per_need - place
    return picks, sorted(weight, key=weight.get, reverse=True)


# Verdicts are not the local model's job: in review it claimed support that did not exist.
# Code only says where a named tool is written; the writer decides what that proves.
TOOLS = ('SQL', 'Python', 'R', 'Java', 'Scala', 'Excel', 'Tableau', 'Power BI', 'Looker', 'Alteryx', 'dbt', 'Airflow',
         'Dagster', 'Spark', 'Kafka', 'Snowflake', 'Redshift', 'BigQuery', 'Databricks', 'Teradata', 'SQL Server', 'Postgres',
         'PostgreSQL', 'MySQL', 'AWS', 'Azure', 'GCP', 'Docker', 'Kubernetes', 'Terraform', 'CI/CD', 'Git', 'Linux',
         'LangChain', 'PyTorch', 'TensorFlow', 'Fivetran', 'Hex', 'Sigma', 'Mode', 'Salesforce')
PAID_SINCE = date(2024, 1, 1)   # first month of paid work


def named(tool, text):
    flags = 0 if len(tool) <= 3 else re.I
    return bool(re.search(rf'(?<![\w/]){re.escape(tool)}(?![\w/])', text, flags))


def tool_evidence(need, units):
    found = []
    for tool in TOOLS:
        if not named(tool, need):
            continue
        where = [u for u in units if named(tool, u['text'] + u['title'])]
        paid = any(u['title'].startswith(PAID) for u in where)
        found.append(f"{tool}: {'paid section' if paid else 'personal projects only' if where else 'NOT IN BANK'}")
    return '; '.join(found) or 'no named tool: judge from the evidence'


def packet(posting, bank, cache, *, post=_post, keep=4, budget=36000):
    """The evidence a writer needs for one posting. Cached by posting, bank and model."""
    key = hashlib.sha256('\0'.join((VERSION, MODEL, posting, bank)).encode()).hexdigest()[:20]
    saved = Path(cache) / f'packet-{key}.md'
    if saved.exists():
        text = saved.read_text(encoding='utf-8')
        _log(cache, key, True, 0, len(bank), len(text))
        return text, True
    if len(posting.strip()) < 600:
        raise ValueError('the saved posting has no job description')
    started = time.monotonic()
    with one_at_a_time(cache):
        found = requirements(posting, post=post)
        units = [s for s in sections(bank) if not s['title'].lower().startswith('notes and limits')]
        needs = [r['text'] for r in found]
        picks, order = rank(needs, units, post=post) if needs else ([], [])
    by_id = {u['id']: u for u in units}
    facts = posting_facts(posting)
    lines = ['# Evidence packet (local model: advice, not verified)',
             'Extracted requirements may be incomplete: read the posting. No fit verdict is made here.',
             f'Paid experience computed from {PAID_SINCE:%b %Y}: {(date.today() - PAID_SINCE).days / 365.25:.1f} years.',
             'Posting facts: ' + json.dumps(facts, ensure_ascii=False), '', '## Requirements']
    lines += [f"- {r['level'].upper()} | {r['text']} | {tool_evidence(r['text'], units)}" for r in found]
    lines += ['', '## Limits (always apply)', limits(bank), '', '## Evidence: all paid work in full, then the closest personal projects']
    paid = [i for i in order if by_id[i]['title'].startswith(PAID)][:keep - 3]
    # All paid work goes in whole: cut entries made the writer search the Bank again, which cost more than it saved.
    paid = [u['id'] for u in units if u['title'].startswith(PAID)]
    chosen, used = [], 0
    for i in paid + [i for i in order if i not in paid][:keep]:
        block = f"\n### [{i}] {by_id[i]['title']}\n{by_id[i]['text'][:4000 if i in paid else 2000]}"
        if i not in paid and used + len(block) > budget:
            break
        lines.append(block)
        chosen.append(i)
        used += len(block)
    others = dict.fromkeys(by_id[i]['title'].split(' / ')[0] for i in order if i not in chosen)
    lines += ['', '## Also relevant (read in the Career Bank if needed)', '; '.join(list(others)[:12])]
    text = '\n'.join(lines) + '\n'
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(text, encoding='utf-8')
    saved.with_suffix('.json').write_text(json.dumps({
        'model': MODEL, 'embedding_model': EMBED, 'prompt_version': VERSION, 'fingerprint': key,
        'requirements_grounded': len(found), 'facts': facts,
        'evidence_ids': chosen}, indent=2, ensure_ascii=False), encoding='utf-8')
    _log(cache, key, False, time.monotonic() - started, len(bank), len(text))
    return text, False


def _log(cache, key, hit, seconds, bank_chars, packet_chars):
    with open(Path(cache) / 'metrics.jsonl', 'a', encoding='utf-8') as handle:
        handle.write(json.dumps({'key': key, 'cache_hit': hit, 'seconds': round(seconds, 1),
                                 'bank_chars': bank_chars, 'packet_chars': packet_chars}) + '\n')


def stats(cache):
    path = Path(cache) / 'metrics.jsonl'
    rows = [json.loads(x) for x in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []
    made = [r for r in rows if not r['cache_hit']]
    saved = sum(r['bank_chars'] - r['packet_chars'] for r in rows)
    return {'packets': len(made), 'cache_hits': len(rows) - len(made),
            'measured_local_seconds': round(sum(r['seconds'] for r in made), 1),
            'estimated_claude_input_tokens_avoided': saved // 4,
            'note': 'Token figure is an estimate (characters / 4), not measured Claude usage.'}


# ---------------------------------------------------------------- deterministic checks

PAID_GAPS = re.compile(r'\b(Spark|Kafka|Kubernetes)\b')   # tools the applicant has not used in paid work
INVENTED_FEELING = re.compile(
    r"\b(passionate|I(?:'ve| have)? always|I(?:'m| am) (?:deeply |truly |genuinely )?(?:excited|thrilled|drawn|inspired)"
    r"|I love\b|dream (?:job|company)|resonates? with me|matters? to me|where it affects whether)", re.I)
GENERIC = re.compile(r'\b(innovative|cutting[- ]edge|world[- ]class|industry[- ]leading|fast[- ]paced|synerg\w+'
                     r'|leverag\w+|spearhead\w+|proven track record|esteemed|delve)\b', re.I)
# Phone numbers, links, addresses and grade averages are not career claims.
CONTACT = re.compile(r'\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}|\S+@\S+|\S+\.(?:com|io)/\S*|GPA:?\s*[\d./]+')
NUMBER = re.compile(r'(?<![\w.])\d[\d,]*(?:\.\d+)?%?')


def _numbers(text):
    return {n.replace(',', '').rstrip('.') for n in NUMBER.findall(text)}


def lint(text, kind, bank, posting='', letter='', question=''):
    """Findings as (code, detail). kind: resume, letter or answer."""
    found = []
    for match in re.finditer(r'\b(\w+) \1\b', text, re.I):
        if not match[1].isdigit():
            found.append(('repeated-word', match[0]))
    for match in re.finditer(r'\b((?:\w+ )?(?:of|to|in|for|with) [\w%]+)\b[^.\n]{0,25}?\bof \w+', text):
        head = match[0].split(' of ')
        if len(head) > 2 and head[1].split()[0] == head[2].split()[0]:
            found.append(('garbled', match[0]))
    for match in re.finditer(r'\b(\w{5,}) of (?:[\w-]+ ){0,3}\1\b', text, re.I):
        found.append(('garbled', match[0]))
    for match in re.finditer(r'\b\d+ of \d+ (?:cases|model|runs)\b|\b\d+ (?:used|fell back to) the fallback\b', text, re.I):
        found.append(('model-run-count', match[0]))
    for match in re.finditer(r'\b([A-Za-z]+) of \1\b', text, re.I):
        found.append(('garbled', match[0]))
    words = [w for w in re.findall(r"[\w%']+", text.lower())]
    seen, repeats = {}, set()
    for i in range(len(words) - 7):
        run = ' '.join(words[i:i + 8])
        if run in seen and i - seen[run] >= 8:
            repeats.add(run)
        seen.setdefault(run, i)
    found += [('duplicated-text', r) for r in sorted(repeats)[:3]]
    for n in sorted(_numbers(CONTACT.sub(' ', text)) - _numbers(bank) - _numbers(posting)):
        if len(n.rstrip('%')) > 1 and not re.fullmatch(r'(19|20)\d\d', n):
            found.append(('number-not-in-bank', n))
    for sentence in re.split(r'(?<=[.!?])\s+|\n', text):
        if PAID_GAPS.search(sentence) and re.search(r'\b(Northwind|Harbor|at work|in production)\b', sentence, re.I):
            found.append(('paid-limit', sentence.strip()[:160]))
    if kind != 'resume':
        found += [('unconfirmed-feeling', m[0]) for m in INVENTED_FEELING.finditer(text)]
        found += [('generic-phrase', m[0]) for m in GENERIC.finditer(text)]
    if kind == 'answer' and letter:
        mine = [w for w in re.findall(r"[\w%']+", letter.lower())]
        runs = {' '.join(mine[i:i + 10]) for i in range(len(mine) - 9)}
        if any(' '.join(words[i:i + 10]) in runs for i in range(len(words) - 9)):
            found.append(('repeats-cover-letter', 'ten or more words copied from the letter'))
    if kind == 'answer':
        sentences = [s for s in re.split(r'(?<=[.!?])\s+', text.strip()) if s]
        employers = len(set(x.lower() for x in re.findall(r'\b(?:at|in) (northwind|harbor|a personal)', text, re.I)))
        if len(_numbers(text)) >= 4 or (question_type(question) == 'motivation' and (employers >= 2 or len(_numbers(text)) >= 2)):
            found.append(('resume-dumping', f'{employers} jobs and {len(_numbers(text))} figures in one answer'))
        if sum(s.startswith(('I ', 'At ')) for s in sentences) >= 4 and len(sentences) >= 4:
            found.append(('robotic-openings', 'most sentences open with "I" or "At"'))
    return found


PROBLEMS = ('off-question', 'grammar', 'awkward', 'list-of-achievements', 'generic-praise', 'robotic')
SEMANTIC = {'type': 'object', 'required': ['answers_question', 'problems'], 'properties': {
    'answers_question': {'type': 'boolean'}, 'problems': {'type': 'array', 'items': {
        'type': 'object', 'required': ['kind', 'quote'], 'properties': {
            'kind': {'type': 'string', 'enum': list(PROBLEMS)}, 'quote': {'type': 'string'}}}}}}


def semantic(question, text, cache, examples='', *, post=_post):
    """A first opinion on whether an answer fits its question. A problem must quote the answer to count."""
    with one_at_a_time(cache):
        found = ask('Check a job application answer. Most good answers have no problems: return an empty list unless '
                    'you are sure. Kinds: off-question (does not answer what was asked); grammar (a real error); '
                    'awkward (broken or confusing wording); list-of-achievements (two or more separate '
                    'accomplishments strung together where one connected reason was asked); generic-praise (empty '
                    'compliments to the company); robotic (repeated sentence openings). One relevant example with its '
                    'result is good, not a problem. "quote" is copied exactly from the answer.' +
                    (f'\n\nAnswers the applicant approved before, for tone only:\n{examples[:3000]}' if examples else '') +
                    f'\n\nQUESTION ({question_type(question)}): {question}\n\nANSWER:\n{text}', SEMANTIC, post=post, model=CHECK_MODEL)
    body = _plain(text)
    found['problems'] = [p for p in found['problems'] if _plain(p['quote']) and _plain(p['quote']) in body
                         and not (p['kind'] == 'list-of-achievements' and question_type(question) != 'motivation')]
    return found


# ---------------------------------------------------------------- outcomes

FAMILIES = (('AI/ML', r'\b(AI|ML|machine learning|LLM)\b'), ('Analytics Engineer', r'analytics engineer'),
            ('Data Engineer', r'data (platform |software )?engineer|software engineer'),
            ('Data/BI Analyst', r'analyst|business intelligence'))


def family(title):
    return next((name for name, pattern in FAMILIES if re.search(pattern, title, re.I)), 'Other')


def outcomes(rows):
    """Counts from the tracker export, by role family, match and résumé used."""
    table = {}
    for row in rows:
        value = lambda *names: next((row[n].strip() for n in names if (row.get(n) or '').strip()), '')
        response = f"{value('Response Type')} {value('Interview Stage')}".lower()
        for group in (('family', value('Job Family') or family(value('Job Title', 'Title', 'Role'))),
                      ('match', value('Fit', 'Fit Rating', 'Match') or 'not recorded'),
                      ('résumé', value('Résumé Version', 'Resume Version') or 'not recorded')):
            count = table.setdefault(group, dict.fromkeys(('submitted', 'rejected', 'response', 'interview', 'offer'), 0))
            count['submitted'] += 1
            count['rejected'] += 'reject' in response
            count['response'] += bool(value('Response Type', 'Employer Response Date'))
            count['interview'] += bool(re.search(r'interview|screen|onsite|assessment', response))
            count['offer'] += 'offer' in response
            try:
                sent = date.fromisoformat(value('Application Date', 'Date Applied')[:10])
                count.setdefault('days_to_response', []).append(
                    (date.fromisoformat(value('Employer Response Date')[:10]) - sent).days)
            except ValueError:
                pass
    for count in table.values():
        days = count.pop('days_to_response', [])
        count['avg_days'] = round(sum(days) / len(days), 1) if days else '-'
    return table


def interview_packet(folder, bank, cache, out, *, post=_post):
    """One private file for interview practice: posting, exact submitted files and the supporting facts."""
    folder = Path(folder)
    files = sorted(p for p in folder.iterdir() if p.is_file())
    posting = (folder / 'Posting.txt').read_text(encoding='utf-8-sig')
    evidence, _ = packet(posting, bank, cache, post=post)
    lines = [f"# Interview preparation: {', '.join(posting.splitlines()[:2])}", '', '## Submitted files']
    lines += [f'- {p} (SHA-256 {hashlib.sha256(p.read_bytes()).hexdigest()[:16]})' for p in files]
    lines += ['', '## Posting', posting, '', '## Supporting evidence', evidence]
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text('\n'.join(lines), encoding='utf-8')
    return str(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    make = sub.add_parser('packet')
    make.add_argument('--posting', required=True)
    make.add_argument('--bank', required=True)
    make.add_argument('--cache', required=True)
    make.add_argument('--out')
    check = sub.add_parser('lint')
    check.add_argument('--kind', choices=['resume', 'letter', 'answer'], required=True)
    check.add_argument('--text', required=True)
    check.add_argument('--bank', required=True)
    check.add_argument('--posting')
    check.add_argument('--letter')
    check.add_argument('--question', default='')
    natural = sub.add_parser('semantic')
    natural.add_argument('--question', required=True)
    natural.add_argument('--text', required=True)
    natural.add_argument('--cache', required=True)
    natural.add_argument('--examples')
    sub.add_parser('stats').add_argument('--cache', required=True)
    prep = sub.add_parser('interview')
    for flag in ('--folder', '--bank', '--cache', '--out'):
        prep.add_argument(flag, required=True)
    sub.add_parser('outcomes').add_argument('sheet')
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8')
    read = lambda path: Path(path).read_text(encoding='utf-8-sig') if path else ''
    if args.command == 'packet':
        try:
            text, cached = packet(read(args.posting), read(args.bank), args.cache)
        except (OSError, ValueError, KeyError, TimeoutError) as error:
            print(f'Local packet unavailable ({error}). Read the Career Bank directly.', file=sys.stderr)
            return 2
        if args.out:
            Path(args.out).write_text(text, encoding='utf-8')
            print(f'{args.out} ({len(text)} characters, {"cached" if cached else "new"})')
        else:
            print(text)
    elif args.command == 'lint':
        def body_of(source):
            if source and source.lower().endswith('.docx'):
                import docx
                return '\n'.join(p.text for p in docx.Document(source).paragraphs)
            return read(source)
        findings = lint(body_of(args.text), args.kind, read(args.bank), read(args.posting),
                        body_of(args.letter), args.question)
        print('\n'.join(f'{code}: {detail}' for code, detail in findings) or 'no findings')
        return 1 if findings else 0
    elif args.command == 'semantic':
        try:
            print(json.dumps(semantic(args.question, read(args.text), args.cache, read(args.examples)), indent=2, ensure_ascii=False))
        except (OSError, ValueError, KeyError, TimeoutError) as error:
            print(f'Local check unavailable ({error}).', file=sys.stderr)
            return 2
    elif args.command == 'stats':
        print(json.dumps(stats(args.cache), indent=2))
    elif args.command == 'interview':
        print(interview_packet(args.folder, read(args.bank), args.cache, args.out))
    else:
        with open(args.sheet, encoding='utf-8-sig', newline='') as handle:
            table = outcomes(list(csv.DictReader(handle)))
        for (kind, name), count in sorted(table.items()):
            print(f'{kind:8} {name:28} ' + '  '.join(f'{k} {v}' for k, v in count.items()))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
