import unittest

from ai_job_engine.evidence import parse_bank
from ai_job_engine.models import Education
from ai_job_engine.qualification import evaluate, requirement_lines
from test_discovery import NOW, job, preferences
from test_engine import BANK, profile
import test_pipeline_alternatives as alternatives


class HardRequirementTests(unittest.TestCase):
    setUp = alternatives.PipelineAlternativeTests.setUp
    evaluate = alternatives.PipelineAlternativeTests.evaluate

    def test_unmet_hard_requirement_caps_at_reach_without_rejecting(self):
        for requirement in ('Proficient with SQL and pandas.', 'Must have 8 years of professional SQL experience.'):
            with self.subTest(requirement=requirement):
                result = self.evaluate(requirement)
                self.assertEqual(result.outcome, 'Reach', result)
                self.assertTrue(any(r.startswith('Hard requirements not met') for r in result.reasons), result)

    def test_missing_preference_does_not_cap(self):
        result = self.evaluate('Required qualifications\nProficient with SQL.\nPreferred qualifications\nExperience with pandas.')
        self.assertFalse(any(r.startswith('Hard requirements not met') for r in result.reasons), result)
        self.assertIn(result.outcome, {'Confident', 'Target'}, result)

    def assess_with_degree(self, requirement):
        p = profile().model_copy(update={'education': [Education(degree='Bachelor of Science in Data Science', school='Example University', year='2023')]})
        item = job(descriptionPlain="About You\n" + requirement)
        return evaluate(item, p, parse_bank(BANK, p, 'synthetic-revision'), preferences(), clock=lambda: NOW)

    def test_examples_and_degree_alternatives_do_not_cap(self):
        for requirement in ('Proficient with SQL and data processing tools such as pandas.',
                            "Must have SQL. Bachelor's degree or equivalent (minimum 12 years) work experience required."):
            with self.subTest(requirement=requirement):
                result = self.assess_with_degree(requirement)
                self.assertFalse(any(r.startswith('Hard requirements not met') for r in result.reasons), result)

    def test_unmet_advanced_degree_caps(self):
        result = self.assess_with_degree('Must have SQL. Masters in Statistics or Computer Science required.')
        self.assertIn('Hard requirements not met: advanced degree', result.reasons, result)

    def test_not_required_heading_is_a_preference(self):
        lines = requirement_lines("What you bring to the team\nExpertise in SQL pipelines.\n"
                                  "What we\u2019d like to see, but not required\nSnowflake or Databricks certifications")
        self.assertEqual([priority for _, priority in lines], ['required', 'preferred'], lines)


if __name__ == '__main__':
    unittest.main()
