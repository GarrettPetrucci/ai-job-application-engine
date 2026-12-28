"""Completeness check of the exported job tracker, run at every 15-application flight.

    python -m ai_job_engine.tracker_check tracker.csv --db <applications.sqlite3>

Reads only. Lists confirmed applications the sheet lacks, duplicate rows, and blank cells by column."""
import argparse
import csv
from pathlib import Path
import sqlite3
import sys

# Blank until an employer answers or the user schedules something: counted, never chased.
WAITING = ('Employer Response Date', 'Response Type', 'Interview Stage', 'Next Action', 'Follow-up Date', 'Notes')


def check(rows, confirmed):
    """rows: the sheet as dicts. confirmed: {application_id: 'Company, Title'}."""
    ids = [r['Application ID'] for r in rows]
    blank = {}
    for row in rows:
        for column, value in row.items():
            if not (value or '').strip() and column not in WAITING:
                blank.setdefault(column, []).append(row['Company'])
    return {'missing': [name for key, name in confirmed.items() if key not in ids],
            'duplicates': sorted({i for i in ids if ids.count(i) > 1}), 'blank': blank}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('sheet', help='CSV export of the Applied tab')
    parser.add_argument('--db', required=True)
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding='utf-8')
    with open(args.sheet, encoding='utf-8-sig', newline='') as handle:
        rows = list(csv.DictReader(handle))
    conn = sqlite3.connect(Path(args.db).resolve().as_uri() + '?mode=ro', uri=True)
    try:
        confirmed = {r[0]: f'{r[1]}, {r[2]}' for r in conn.execute(
            'SELECT s.application_id,j.company,j.title FROM confirmed_submissions s '
            'JOIN applications a ON a.id=s.application_id JOIN jobs j ON j.id=a.job_id')}
    finally:
        conn.close()
    result = check(rows, confirmed)
    print(f'{len(rows)} rows, {len(confirmed)} confirmed applications')
    print('Missing from the sheet:', '; '.join(result['missing']) or 'none')
    print('Duplicate rows:', ', '.join(result['duplicates']) or 'none')
    for column, companies in result['blank'].items():
        print(f'Blank {column}: {len(companies)} ({", ".join(companies)})')
    return 1 if result['missing'] or result['duplicates'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
