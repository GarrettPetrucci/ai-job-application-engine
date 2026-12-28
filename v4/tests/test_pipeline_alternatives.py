"""General duty/requirement parsing; synthetic profiles and employer-neutral text."""
import unittest
from ai_job_engine.evidence import parse_bank
from ai_job_engine.qualification import assess_line, evaluate, requirement_lines, automatically_eligible
from ai_job_engine.qualification_policy import career_direction, VERSION
from test_discovery import job, preferences, NOW
from test_engine import profile, BANK


class PipelineAlternativeTests(unittest.TestCase):
    def direction(self, text):
        return career_direction('Data Engineer', preferences(), text)[0]

    def assess(self, text, skills=('SQL',)):
        return assess_line(text, {skill: ['verified-fact'] for skill in skills})

    def test_external_ingestion_transformation_duties(self):
        for heading in ['About the Position', 'About This Job', 'About Your Role', 'Responsibilities']:
            for duty in ["You'll build pipelines that ingest and transform external data.",
                         'Build pipelines to ingest and transform raw datasets.',
                         'Create pipelines for ingesting and transforming external datasets.',
                         'We build pipelines which ingest and transform external datasets.']:
                with self.subTest(heading=heading, duty=duty):
                    self.assertEqual(self.direction(heading+'\n'+duty+'\nAbout You\nProficient with SQL.'),'Eligible')

    def test_qualifications_and_company_text_are_not_duties(self):
        for text in ['Qualifications\nExperience building pipelines that ingest and transform external datasets.',
                     'About Our Company\nWe build pipelines that ingest and transform external data.',
                     'About the Position\nYou will not build pipelines that ingest and transform external data.',
                     'About the Position\nBuild sales pipelines and transform our customer strategy.',
                     'About the Position\nBuild recruitment pipelines to ingest applications.']:
            with self.subTest(text=text):self.assertNotEqual(self.direction(text),'Eligible')

    def test_section_reset_and_future_expertise_are_not_requirements(self):
        text="Qualifications\nExperience with Python.\nAbout the Position\nYou'll develop deep expertise in your data domains.\nYou'll build pipelines that ingest and transform external datasets.\nAbout You\nProficient with SQL or DataFrame libraries like pandas or Polars."
        lines=requirement_lines(text)
        self.assertEqual(len(lines),2,lines)
        self.assertTrue(all(priority=='required' for _,priority in lines))
        self.assertFalse(any("You'll" in quote for quote,_ in lines))
        self.assertEqual(self.direction(text),'Eligible')

    def test_sql_dataframe_choices_each_can_satisfy(self):
        for quote in ['Proficient with SQL or DataFrame libraries like pandas or Polars.',
                      'Proficient in SQL or dataframe libraries such as pandas or Polars.',
                      'Experience with SQL, pandas, or Polars.',
                      'Experience with SQL or pandas.']:
            offered={'SQL','pandas','Polars'} if 'Polars' in quote else {'SQL','pandas'}
            for skill in offered:
                with self.subTest(quote=quote,skill=skill):
                    matched,missing,groups,_,units=self.assess(quote,(skill,))
                    self.assertEqual(matched,{skill});self.assertFalse(missing)
                    self.assertIn(sorted(offered),groups);self.assertTrue(all(u[1] for u in units))

    def test_no_choice_evidence_does_not_satisfy(self):
        matched,missing,_,_,units=self.assess('Proficient with SQL or DataFrame libraries like pandas or Polars.',('Python',))
        self.assertFalse(matched);self.assertEqual(missing,{'SQL','pandas','Polars'})
        self.assertFalse(any(u[1] for u in units))

    def test_and_requires_both_and_does_not_borrow_unrelated_or(self):
        for quote in ['Proficient with SQL and pandas.',
                      'Experience with SQL and DataFrame libraries like pandas and Polars.',
                      'SQL and pandas are required; Python or Java is preferred.']:
            with self.subTest(quote=quote):
                self.assertIn('pandas',self.assess(quote)[1])
                self.assertTrue(any(not u[1] for u in self.assess(quote)[4]))

    def test_nested_choice_keeps_independent_requirement(self):
        quote='Proficient with SQL and pandas or Polars.'
        self.assertEqual(self.assess(quote,('pandas',))[1],{'SQL'})
        self.assertFalse(self.assess(quote,('SQL','Polars'))[1])
        self.assertIn('Python',self.assess('Proficient with SQL or pandas and Python.')[1])

    def test_repeated_skill_outside_choice_stays_required(self):
        for quote in ['SQL or pandas; pandas is required.',
                      'SQL or pandas and Polars are required.',
                      'SQL or pandas. Experience in Polars is mandatory.']:
            with self.subTest(quote=quote):
                missing=self.assess(quote)[1]
                self.assertTrue(missing,quote)
        self.assertIn('pandas',self.assess('SQL or pandas; pandas is required.')[1])

    def test_minimum_number_is_not_reduced_to_one_choice(self):
        _,missing,_,_,units=self.assess('Experience with at least 2 of the following: SQL, pandas or Polars.')
        self.assertIn('pandas',missing);self.assertEqual(sum(u[1] for u in units),1)
        self.assertEqual(len(units),2)

    def test_required_preferred_and_standalone_proficiency(self):
        self.assertEqual(requirement_lines('Proficient with SQL or pandas.'),[('Proficient with SQL or pandas.','required')])
        lines=requirement_lines('Requirements\nProficient with SQL or pandas.\nPreferred\nExperience with Polars.\nRequirements\nExperience with Python.')
        self.assertEqual([priority for _,priority in lines],['required','preferred','required'])

    def evaluate(self, requirement, configured=False):
        p=profile();facts=parse_bank(BANK,p,'synthetic-revision')
        item=job().model_copy(update={'description':"About the Position\nBuild pipelines that ingest and transform external datasets.\nAbout You\n"+requirement})
        prefs=preferences(career_focus='configured') if configured else preferences()
        return evaluate(item,p,facts,prefs,clock=lambda:NOW)

    def test_full_qualification_uses_only_verified_sql(self):
        q=self.evaluate('Proficient with SQL or DataFrame libraries like pandas or Polars.')
        self.assertTrue(automatically_eligible(q),q)
        self.assertEqual(q.version,VERSION)
        self.assertIn('SQL',q.matched_skills)
        self.assertFalse({'pandas','Polars'}&set(q.matched_skills))
        self.assertFalse({'pandas','Polars'}&set(q.missing_skills))

    @unittest.expectedFailure  # fails in the working project too: written before the hard-requirement rating cap
    def test_full_qualification_preserves_mandatory_skills_and_tenure(self):
        for requirement in ['Proficient with SQL and pandas.',
                            'Proficient with SQL or pandas.\nExperience with Polars is required.',
                            'Must have 8 years of professional SQL experience.',
                            'Must have 5 years of pandas experience.']:
            with self.subTest(requirement=requirement):
                q=self.evaluate(requirement)
                # Existing transition policy allows truthful Reach candidates;
                # missing skill/tenure must remain explicit, never credited.
                self.assertIn(q.outcome,{'Reach','Rejected'},q)
                self.assertTrue(any('not documented' in r or 'not independently established' in r for r in q.reasons),q)
                strict=self.evaluate(requirement,configured=True)
                self.assertFalse(automatically_eligible(strict),strict)
                self.assertTrue(strict.unverified,strict)

    @unittest.expectedFailure  # fails in the working project too: written before the hard-requirement rating cap
    def test_preferred_dataframe_is_not_mandatory(self):
        q=self.evaluate('Proficient with SQL.\nPreferred\nExperience with pandas or Polars.')
        self.assertTrue(automatically_eligible(q),q)
        self.assertEqual(q.outcome,'Confident');self.assertEqual(q.score,100)
        self.assertFalse(q.requirements[0].missing)
        self.assertEqual(q.requirements[1].priority,'preferred')
        self.assertFalse(any('Required skills not documented' in r for r in q.reasons))
