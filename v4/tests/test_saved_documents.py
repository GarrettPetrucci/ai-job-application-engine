"""Submitted documents: the exact recorded file is copied once, originals and earlier copies survive."""
import hashlib
from pathlib import Path
import unittest

from ai_job_engine import saved_documents
import test_engine as fixtures
import test_pipeline as base

URL = 'https://job-boards.greenhouse.io/exampleco/jobs/8000009'


class SavedDocumentTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp
    add = base.PipelineTests.add
    step = base.PipelineTests.step
    confirm = base.PipelineTests.confirm

    def submitted(self):
        job, app = self.add(company='Company A', url=URL)
        source = self.engine.workspace.path('Resume.pdf')
        source.write_bytes(b'%PDF-1 the sent version')
        self.step(job, 'documents', evidence={'files': [{'path': str(source),
                                                         'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}]})
        self.confirm(app, url=URL)
        return job, source

    def test_the_sent_file_and_receipt_are_saved_and_listed(self):
        job, source = self.submitted()
        first = saved_documents.save(self.engine, self.profile.id, job)
        self.assertEqual((first['files'], first['missing']), (['Resume.pdf', 'Posting.txt', 'Receipt.txt'], []))
        self.assertEqual(saved_documents.save(self.engine, self.profile.id, job), first)
        row = saved_documents.listing(self.engine, self.profile.id)['applications'][0]
        self.assertEqual((row['company'], row['files']), ('Company A', first['files']))
        self.assertEqual(saved_documents.document(self.engine, self.profile.id, job, 'Resume.pdf')[1], source.read_bytes())
        with self.assertRaises(ValueError):
            saved_documents.document(self.engine, self.profile.id, job, '.submitted.json')

    def test_a_later_edit_is_never_passed_off_as_what_was_sent(self):
        job, source = self.submitted()
        saved = saved_documents.save(self.engine, self.profile.id, job)
        source.write_bytes(b'%PDF-1 edited afterwards')
        again = saved_documents.save(self.engine, self.profile.id, job)
        self.assertTrue(again['missing'])
        self.assertEqual((Path(saved['folder']) / 'Resume.pdf').read_bytes(), b'%PDF-1 the sent version')
        self.assertTrue((Path(saved['folder']) / 'Receipt.txt').is_file())

    def test_an_unconfirmed_job_is_prepared_and_has_no_receipt(self):
        job, _ = self.add(company='Company B', url=URL.replace('009', '010'))
        saved = saved_documents.save(self.engine, self.profile.id, job)
        self.assertEqual((Path(saved['folder']).name, saved['files']), ('Prepared', ['Posting.txt']))
        self.assertEqual(saved_documents.listing(self.engine, self.profile.id)['applications'], [])


    def test_a_worked_job_without_an_application_is_still_prepared(self):
        job, _ = self.add(company='Company C', url=URL.replace('009', '011'))
        with self.engine.db.connect(transaction=True) as conn:
            conn.execute('DELETE FROM applications WHERE job_id=?', (job,))
        self.step(job, 'verify', evidence={'official_url': URL.replace('009', '011'), 'checked_at': base.ago(minutes=5),
                                           'proof': 'Apply button'})
        self.assertEqual(saved_documents.save(self.engine, self.profile.id, job)['files'], ['Posting.txt'])


if __name__ == '__main__':
    unittest.main()
