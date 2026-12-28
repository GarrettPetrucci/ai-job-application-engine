"""Local tests for application copies and immutable document versions."""
import hashlib
import json
import os
from pathlib import Path
import unittest

from ai_job_engine.application_folders import backfill, sync_package
from ai_job_engine.documents import windows_units
from ai_job_engine.providers import DemoWriter
import test_engine as fixtures


class ApplicationFolderTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def prepare(self, title, suffix, *, retry=False, company='Example Employer'):
        job = fixtures.JOB.model_copy(update={'company':company,'title':title,
                                    'url':f'https://jobs.lever.co/example/{suffix}'})
        return self.engine.prepare(self.profile.id,job,writer=DemoWriter(),retry=retry)

    def folder(self, application):
        return self.engine.application_folder(application['id'],self.profile.id)

    def test_automatic_copy_and_two_roles_at_one_company(self):
        first = self.prepare('Data Engineer','first')
        second = self.prepare('Analytics Engineer','second')
        self.assertEqual(self.folder(first).parent,self.folder(second).parent)
        self.assertNotEqual(self.folder(first),self.folder(second))
        for app, role in ((first,'Data Engineer'),(second,'Analytics Engineer')):
            folder = self.folder(app)
            files = self.engine.document_paths(app['id'],self.profile.id,readable=False)
            expected = next(folder.glob('Resume*.docx'))
            self.assertEqual(expected.read_bytes(),files['resume'].read_bytes())
            self.assertFalse(os.path.samefile(expected,files['resume']))
            details = (folder/'Application_Details.txt').read_text(encoding='utf-8')
            self.assertIn('Exact position: '+role,details)
            self.assertIn('Official application link (saved): https://jobs.lever.co/',details)
            self.assertIn('Documents validated:',details)
        saved = sync_package(self.engine,self.profile.id,{'application_id':first['id'],
            'manual_destination':{'verified':False,'url':'https://himalayas.app/example'}})
        self.assertIn('https://jobs.lever.co/example/first',(saved/'Application_Details.txt').read_text(encoding='utf-8'))

    def test_backfill_verified_pdf_and_synchronize_new_version(self):
        old = self.prepare('Data Engineer','stable')
        owner, app_id = self.profile.id, old['id']
        old_run = old['latest_run_id']
        canonical = self.engine.document_paths(app_id,owner,readable=False)['resume']
        data = canonical.read_bytes()
        pdf = canonical.with_suffix('.pdf')
        payload = b'%PDF-1.4\ncontrolled PDF proof\n%%EOF\n'
        pdf.write_bytes(payload)
        proof = canonical.parent/'layout'/'resume'/'pdf-proof.json'
        proof.parent.mkdir(parents=True)
        proof.write_text(json.dumps({'status':'rendered','text_matches':True,'docx_unchanged':True,
            'docx_sha256':hashlib.sha256(data).hexdigest(),'pdf_sha256':hashlib.sha256(payload).hexdigest()}),encoding='utf-8')
        folder = self.folder(old)
        copy = next(folder.glob('Resume*.pdf'))
        copy.unlink()
        result = backfill(self.engine,owner)
        self.assertEqual([item['status'] for item in result],['copied'])
        self.assertEqual(copy.read_bytes(),payload)
        new = self.prepare('Data Engineer','stable',retry=True)
        self.assertNotEqual(new['latest_run_id'],old_run)
        self.assertEqual(self.folder(new),folder)
        self.assertFalse(copy.exists())
        self.assertEqual((folder/'.versions'/old_run/copy.name).read_bytes(),payload)
        self.assertEqual((canonical.read_bytes(),pdf.read_bytes()),(data,payload))
        self.assertEqual(self.engine.db.run(old_run,owner)['status'],'COMPLETE')

    def test_safe_paths_and_existing_edited_copy(self):
        app = self.prepare('Data Engineer '+('🧪'+'/*:')*80,'long',company='CON')
        folder = self.folder(app)
        resume = next(folder.glob('Resume*.docx'))
        self.assertEqual(folder.parent.name,'_CON')
        self.assertLessEqual(windows_units(str(resume)),240)
        resume.write_bytes(b'personal edits')
        with self.assertRaisesRegex(ValueError,'local edits'):
            sync_package(self.engine,self.profile.id,{'application_id':app['id']})
        self.assertEqual(resume.read_bytes(),b'personal edits')


    def test_backfill_is_idempotent_and_does_not_change_database_or_originals(self):
        app=self.prepare('Data Engineer','backfill')
        files=self.engine.document_paths(app['id'],self.profile.id,readable=False)
        before={k:hashlib.sha256(p.read_bytes()).hexdigest() for k,p in files.items()}
        db_before=self.engine.workspace.database.read_bytes()
        folder=self.folder(app)
        first={p.relative_to(folder):p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        backfill(self.engine,self.profile.id)
        second={p.relative_to(folder):p.read_bytes() for p in folder.rglob('*') if p.is_file()}
        self.assertEqual(first,second)
        self.assertEqual(self.engine.workspace.database.read_bytes(),db_before)
        self.assertEqual(before,{k:hashlib.sha256(p.read_bytes()).hexdigest() for k,p in files.items()})

    def test_confirmed_package_is_pinned_and_duplicate_titles_do_not_collide(self):
        old=self.prepare('Data Engineer','confirmed')
        current=self.prepare('Data Engineer','confirmed',retry=True)
        with self.engine.db.connect(transaction=True) as connection:
            connection.execute('UPDATE applications SET latest_run_id=? WHERE id=?',(old['latest_run_id'],old['id']))
        self.engine.db.record_manual_submission(old['id'],self.profile.id,submitted_at='2026-01-01T12:00:00Z',
            confirmed_by='Fixture',evidence='Synthetic fixture receipt',destination='Fixture',confirmed=True)
        with self.engine.db.connect(transaction=True) as connection:
            connection.execute('UPDATE applications SET latest_run_id=? WHERE id=?',(current['latest_run_id'],old['id']))
        folder=self.folder(current)
        manifest=json.loads((folder/'.package.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['run_id'],old['latest_run_id'])
        self.assertIn('Current application status: Applied',(folder/'Application_Details.txt').read_text())
        other=self.prepare('Data Engineer','different-posting')
        self.assertNotEqual(self.folder(other),folder)
        self.assertEqual(self.folder(other).parent,folder.parent)

    def test_not_pursuing_blocks_direct_repreparation_until_reconsidered(self):
        from ai_job_engine.application_queue import disposition,note_for
        app=self.prepare('Data Engineer','decided')
        owner=self.profile.id
        row={'application_id':app['id'],'job_id':app['job_id'],'status':app['status'],'review_level':'Documents Ready'}
        disposition(self.engine,owner,row,'Not Pursuing',reason='References required upfront.')
        folder=self.folder(app)
        self.assertIn('References required upfront.',(folder/'Application_Details.txt').read_text())
        with self.assertRaisesRegex(ValueError,'Not Pursuing'):
            self.prepare('Data Engineer','decided',retry=True)
        self.assertEqual(self.engine.db.application(app['id'],owner)['latest_run_id'],app['latest_run_id'])
        disposition(self.engine,owner,row,'Reconsider')
        note=json.loads(note_for(self.engine,owner,app['job_id'])['details_json'])
        self.assertFalse(note['not_pursuing'])
        self.assertTrue(note['manual_only'])
        self.assertFalse(note['retry_requested'])
