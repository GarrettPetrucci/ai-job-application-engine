"""Which saved postings are gone from the employer's own job board.

Only Greenhouse and Lever publish a list that can be checked. Anything else (LinkedIn, Himalayas, a board that
does not load) is left as it was: not being able to check is never treated as closed. Reads the database only.

    python -m ai_job_engine.expired --db <applications.sqlite3>
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen

FILE = 'expired_jobs.json'


def _key(text):
    return re.sub(r'\W+', '', str(text or '').casefold())


def posting(company, url):
    """(service, board, posting id, board is certain) for a checkable address, else None."""
    parts = urlsplit(url or '')
    host, path = (parts.hostname or '').lower(), parts.path.split('/')
    if host.endswith('greenhouse.io') and len(path) > 3 and path[2] == 'jobs':
        return 'greenhouse', path[1], path[3], True
    if host == 'jobs.lever.co' and len(path) > 2 and path[2]:
        return 'lever', path[1], path[2], True
    jid = parse_qs(parts.query).get('gh_jid', [''])[0]
    return ('greenhouse', _key(company), jid, False) if jid and _key(company) else None


def fetch(service, board):
    """The ids open on a board now, or None when the board could not be read."""
    url = (f'https://boards-api.greenhouse.io/v1/boards/{board}/jobs' if service == 'greenhouse'
           else f'https://api.lever.co/v0/postings/{board}?mode=json')
    try:
        with urlopen(Request(url, headers={'User-Agent': 'job-check'}), timeout=30) as reply:
            data = json.load(reply)
        return {str(row['id']) for row in (data['jobs'] if service == 'greenhouse' else data)}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def check(jobs, read=fetch):
    """`jobs` is [(job id, company, url)]. Returns ([closed ids], [open ids])."""
    found = {job_id: posting(company, url) for job_id, company, url in jobs}
    certain = {(_key(company), p[0]): p[1] for job_id, company, _ in jobs
               if (p := found[job_id]) and p[3]}
    for job_id, company, _ in jobs:
        p = found[job_id]
        if p and not p[3] and (_key(company), p[0]) in certain:
            found[job_id] = (p[0], certain[_key(company), p[0]], p[2], True)
    boards = sorted({p[:2] for p in found.values() if p})
    with ThreadPoolExecutor(8) as pool:
        listed = dict(zip(boards, pool.map(lambda b: read(*b), boards)))
    # A board name guessed from the company counts only once it lists one of that company's postings.
    proven = {p[:2] for p in found.values() if p and (p[3] or (listed[p[:2]] and p[2] in listed[p[:2]]))}
    closed, live = [], []
    for job_id, p in found.items():
        if p and p[:2] in proven and listed[p[:2]]:
            (live if p[2] in listed[p[:2]] else closed).append(job_id)
    return closed, live


def load(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        return set(data['closed']), set(data['open'])
    except (OSError, ValueError, KeyError, TypeError):
        return set(), set()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Check which saved postings are no longer open.')
    parser.add_argument('--db', required=True)
    args = parser.parse_args(argv)
    db = Path(args.db).resolve()
    conn = sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)
    try:
        jobs = conn.execute('SELECT id, company, url FROM jobs').fetchall()
    finally:
        conn.close()
    closed, live = check(jobs)
    db.with_name(FILE).write_text(json.dumps(
        {'checked_at': datetime.now(timezone.utc).isoformat(), 'closed': closed, 'open': live}), encoding='utf-8')
    print(f'{len(jobs)} saved postings: {len(closed)} closed, {len(live)} still open, '
          f'{len(jobs) - len(closed) - len(live)} cannot be checked.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
