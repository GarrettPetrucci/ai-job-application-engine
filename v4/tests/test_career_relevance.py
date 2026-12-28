import unittest

from ai_job_engine.career_relevance import applied_from, counts, relevance


class CareerRelevanceTests(unittest.TestCase):
    def test_titles_are_judged_by_career_goals(self):
        for title in ('Senior Data Engineer', 'Staff Analytics Engineer', 'AI Engineer', 'Business Intelligence Developer',
                      'People Data Analyst', 'Principal Machine Learning Engineer', 'Software Engineer, Data Platform'):
            self.assertEqual(relevance(title), 'related', title)
        for title in ('Data Scientist', 'Software Engineer, Backend', 'Forward Deployed Engineer'):
            self.assertEqual(relevance(title), 'ambiguous', title)
        for title in ('Account Executive, Data & AI', 'Data Center Technician', 'AI Data Annotator', 'Product Designer',
                      'Senior Security Analyst', 'iOS Software Engineer', 'Data Engineering Intern', ''):
            self.assertEqual(relevance(title), 'unrelated', title)

    def test_duplicates_count_once_and_the_two_parts_add_up(self):
        jobs = {i: {'company': 'Acme', 'title': t} for i, t in enumerate(
            ['Data Engineer', 'Data Engineer II', 'Data Scientist', 'Recruiter'])}
        result = counts({'a': {0, 1}, 'b': {2}, 'c': {3}}, jobs)
        self.assertEqual(result, {'total': 3, 'related': 2, 'unrelated': 1, 'ambiguous': 1, 'expired': 0})

    def test_a_repost_under_a_new_link_is_one_job(self):
        jobs = {i: {'company': 'Acme', 'title': 'Data Engineer'} for i in range(4)}
        groups = {i: {i} for i in jobs}
        self.assertEqual(counts(groups, jobs, {0: 'New York', 1: 'New York', 2: 'Boston'})['total'], 3)

    def test_sources_and_application_sites_come_from_the_data(self):
        jobs = {1: {'company': 'A', 'title': 'Data Engineer', 'url': 'https://www.linkedin.com/jobs/view/1', 'created_at': 'a'},
                2: {'company': 'B', 'title': 'Data Engineer', 'url': 'https://acme.com/jobs?gh_jid=2', 'created_at': 'a'},
                3: {'company': 'C', 'title': 'Recruiter', 'url': 'https://example.org/3', 'created_at': 'a'}}
        sources = {1: 'job_alert', 2: 'greenhouse', 3: 'brand_new_board'}
        result = counts({i: {i} for i in jobs}, jobs, {}, sources)
        self.assertEqual(result['sources'], [['Brand New Board', 1], ['Greenhouse', 1], ['LinkedIn', 1]])
        applied = applied_from([(1, 'https://job-boards.greenhouse.io/a/jobs/1'), (2, 'https://acme.com/thanks'),
                                (3, 'https://jobs.lever.co/c/3/thanks')], jobs, sources)
        self.assertEqual(applied, [['Company websites', 1], ['Lever', 1], ['LinkedIn', 1]])


if __name__ == '__main__':
    unittest.main()
