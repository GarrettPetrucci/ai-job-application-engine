"""The local preparation and checking step, with made-up text and a fake model."""
import json
from pathlib import Path
import tempfile
import unittest

from ai_job_engine import local_quality as q

BANK = """# Bank
## Northwind — Order Intake Validation Framework
Built a SQL Server intake framework that validates 40 daily files.
## Personal Projects - Toy Tracker
A Python tracker.
## Notes and Limits
No paid AWS experience.
## Reusable Application Answers
An unapproved draft that says 777 things.
"""
POSTING = 'Exampleco\nData Engineer\n' + 'We need strong SQL skills. Kubernetes is a plus. Pay $100,000 - $120,000. Remote. ' * 10


def fake():
    calls = []

    def post(route, payload):
        calls.append(route)
        if route == '/api/embed':
            return {'embeddings': [[1.0, 0.0] for _ in payload['input']]}
        if 'candidate requirements' in payload['prompt']:
            found = [{'text': 'SQL', 'quote': 'strong SQL skills', 'level': 'required'},
                     {'text': 'Cobol', 'quote': 'deep Cobol mastery', 'level': 'required'}]
            return {'response': json.dumps({'requirements': found})}
        return {'response': json.dumps({'answers_question': True, 'problems': [
            {'kind': 'awkward', 'quote': 'words that are not there'}, {'kind': 'awkward', 'quote': 'real words'}]})}
    return post, calls


class LocalQualityTests(unittest.TestCase):
    def test_packet_keeps_only_quoted_requirements_and_claims_nothing_without_evidence(self):
        with tempfile.TemporaryDirectory() as cache:
            post, calls = fake()
            text, cached = q.packet(POSTING, BANK, cache, post=post)
            self.assertFalse(cached)
            self.assertIn('REQUIRED | SQL | SQL: paid section', text)
            self.assertNotIn('supported', text)   # the local model gives no verdict
            self.assertNotIn('Cobol', text)
            self.assertIn('No paid AWS experience.', text)
            self.assertIn('Order Intake', text)
            self.assertNotIn('777', text)
            again, cached = q.packet(POSTING, BANK, cache, post=post)
            self.assertEqual((again, cached, len(calls)), (text, True, len(calls)))
            self.assertFalse(q.packet(POSTING, BANK + '\n## New\nfact', cache, post=post)[1])   # Bank changed
            self.assertEqual(q.stats(cache)['cache_hits'], 1)
            self.assertFalse((Path(cache) / 'ollama.lock').exists())

    def test_tools_are_located_not_judged(self):
        units = q.sections(BANK)
        self.assertEqual(q.tool_evidence('Production dbt and SQL Server', units),
                         'SQL: paid section; dbt: NOT IN BANK; SQL Server: paid section')
        self.assertEqual(q.tool_evidence('Python', units), 'Python: personal projects only')

    def test_a_posting_without_a_description_is_refused(self):
        with tempfile.TemporaryDirectory() as cache:
            with self.assertRaises(ValueError):
                q.packet('Exampleco\nData Engineer\nhttps://example.test', BANK, cache, post=fake()[0])

    def test_rules_catch_the_known_defects_and_pass_clean_text(self):
        def codes(text, kind='letter', question=''):
            return {c for c, _ in q.lint(text, kind, BANK, question=question)}
        self.assertIn('garbled', codes('About 40 files of previously rejected files.', 'resume'))
        self.assertIn('unconfirmed-feeling', codes('I care where it affects whether someone gets care.'))
        self.assertIn('number-not-in-bank', codes('I saved 4000 hours.'))
        self.assertIn('paid-limit', codes('At Northwind I ran pipelines on Spark.'))
        self.assertIn('resume-dumping', codes('At Northwind I did one thing. At Harbor I did another.', 'answer',
                                              'Why are you interested in this role?'))
        self.assertEqual(codes('Call (555) 555-0100. GPA 3.50. Validates 40 daily files.', 'resume'), set())

    def test_model_problems_must_quote_the_answer(self):
        with tempfile.TemporaryDirectory() as cache:
            found = q.semantic('Why this role?', 'Some real words here.', cache, post=fake()[0])
        self.assertEqual([p['quote'] for p in found['problems']], ['real words'])

    def test_posting_facts_and_question_types(self):
        facts = q.posting_facts(POSTING + ' This remote role is open to candidates residing in the US except NYC.')
        self.assertEqual((facts['salary'], facts['title']), ('$100,000 - $120,000', 'Data Engineer'))
        self.assertTrue(facts['location_limits'])
        self.assertEqual(q.question_type('Why are you interested in working here?'), 'motivation')
        self.assertEqual(q.question_type('Will you require sponsorship?'), 'eligibility')
        self.assertEqual(q.question_type('By clicking you consent to our policy.'), 'consent')

    def test_outcomes_by_role_family(self):
        table = q.outcomes([{'Job Title': 'Senior Data Engineer', 'Application Date': '2026-12-01',
                             'Employer Response Date': '2026-12-08', 'Response Type': 'Interview invite',
                             'Interview Stage': ''}])
        row = table[('family', 'Data Engineer')]
        self.assertEqual((row['submitted'], row['response'], row['interview'], row['avg_days']), (1, 1, 1, 7.0))


if __name__ == '__main__':
    unittest.main()
