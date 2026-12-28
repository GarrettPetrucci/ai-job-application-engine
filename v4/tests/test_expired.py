import unittest

from ai_job_engine.career_relevance import counts
from ai_job_engine.expired import check


class ExpiredTests(unittest.TestCase):
    def test_only_a_posting_missing_from_a_readable_board_is_closed(self):
        boards = {('greenhouse', 'acme'): {'1'}, ('lever', 'beta'): {'a'}, ('greenhouse', 'gamma'): {'9'}}
        jobs = [('open', 'Acme', 'https://job-boards.greenhouse.io/acme/jobs/1'),
                ('gone', 'Acme', 'https://acme.example/careers?gh_jid=2'),
                ('lever', 'Beta', 'https://jobs.lever.co/beta/b'),
                ('down', 'Down', 'https://job-boards.greenhouse.io/down/jobs/3'),
                ('guess', 'Gamma', 'https://gamma.example/jobs?gh_jid=4'),
                ('linkedin', 'Acme', 'https://www.linkedin.com/jobs/view/5')]
        closed, live = check(jobs, read=lambda *board: boards.get(board))
        self.assertEqual((closed, live), (['gone', 'lever'], ['open']))

    def test_expired_leaves_the_totals_unless_something_was_sent(self):
        jobs = {i: {'company': 'A', 'title': f'Data Engineer {i}', 'url': str(i), 'created_at': 'a'} for i in range(3)}
        result = counts({i: {i} for i in jobs}, jobs, closed={0, 1}, applied={1})
        self.assertEqual((result['total'], result['related'], result['expired']), (2, 2, 1))


if __name__ == '__main__':
    unittest.main()
