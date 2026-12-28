"""Submission/status tests use isolated synthetic records, never real employers."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch
from uuid import uuid4

from openpyxl import load_workbook

from ai_job_engine.database import Database
from ai_job_engine.documents import export_excel
from ai_job_engine.evidence import import_bank
from ai_job_engine.models import SubmissionStatus
from ai_job_engine.providers import DemoWriter, DeterministicAnalyzer
import test_engine as fixtures
from test_engine import profile
from test_discovery import FakeSource, job, preferences


class TrackerTests(unittest.TestCase):
    setUp=fixtures.EngineTests.setUp
    prepare=fixtures.EngineTests.prepare

    def discover(self, jobs=None):
        self.engine.set_search_preferences(self.profile.id,preferences())
        source=FakeSource(jobs or [job()])
        batch=self.engine.start_discovery(self.profile.id,source=source)
        self.engine.run_discovery(batch,self.profile.id,source=source)
        return batch

    def workbook(self):
        path=export_excel(self.engine.workspace,self.engine.db,self.profile.id)
        book=load_workbook(path);self.addCleanup(book.close)
        return path,book

    def submit(self,app,**changes):
        arguments=dict(submitted_at='2026-01-01T12:00:00+00:00',confirmed_by='Synthetic reviewer',
            evidence='Fixture: applicant explicitly confirms successful past submission',destination='example.test ATS',confirmed=True)
        arguments.update(changes)
        self.engine.db.record_manual_submission(app['id'],self.profile.id,**arguments)

    def test_preparation_never_enters_submitted_sheet_and_repeat_export_is_stable(self):
        self.discover();self.discover()
        self.prepare()
        _,book=self.workbook()
        self.assertEqual(book.sheetnames,['Discovered Jobs','Applications'])
        self.assertEqual(book['Discovered Jobs'].max_row,2)
        self.assertEqual(book['Applications'].max_row,1)
        self.assertEqual(len(book['Applications'].tables),0)
        _,again=self.workbook()
        self.assertEqual(list(book['Discovered Jobs'].values),list(again['Discovered Jobs'].values))

    def test_explicit_retry_supplies_saved_validation_and_preserves_prior_run(self):
        app=self.prepare();before=self.engine.db.run(app['latest_run_id'],self.profile.id)
        class FeedbackWriter(DemoWriter):
            revision_context={}
            def write(inner,*args):
                self.assertEqual(inner.revision_context['previous_draft'],json.loads(before['draft_json']))
                self.assertEqual(inner.revision_context['validation'],json.loads(before['validation_json']))
                return super().write(*args)
        self.engine.prepare(self.profile.id,fixtures.JOB,retry=True,writer=FeedbackWriter(),analyzer=DeterministicAnalyzer())
        self.assertEqual(self.engine.db.run(app['latest_run_id'],self.profile.id),before)

    def test_rejected_roles_are_retained_and_dates_links_and_tables_are_native(self):
        self.discover([job(),job(2,title='Data Analyst',descriptionPlain='Build dashboards and recurring BI reports.\nQualifications\nExperience with SQL.')])
        _,book=self.workbook();sheet=book['Discovered Jobs']
        self.assertEqual(sheet.max_row,3)
        self.assertIn('Rejected',[sheet.cell(r,14).value for r in (2,3)])
        self.assertIsInstance(sheet['J2'].value,datetime)
        self.assertTrue(sheet['H2'].hyperlink.target.startswith('https://'))
        self.assertEqual(sheet.freeze_panes,'D2')
        self.assertIn('DiscoveredJobs',sheet.tables)

    def test_unknown_original_dates_remain_blank(self):
        self.discover([job().model_copy(update={'original_posted_at':None,'original_posting_evidence':''})])
        _,book=self.workbook();self.assertIsNone(book['Discovered Jobs']['J2'].value)

    def test_confirmed_submission_updates_same_row_and_keeps_status_history(self):
        app=self.prepare();self.submit(app)
        _,book=self.workbook();sheet=book['Applications']
        self.assertEqual(sheet.max_row,2);self.assertEqual(sheet['A2'].value,app['id'])
        self.assertEqual(len(sheet.tables),1)
        self.assertEqual(sheet['L2'].value,SubmissionStatus.SUBMITTED.value)
        self.assertTrue(sheet['P2'].hyperlink.target.startswith('file:'))
        self.engine.db.record_application_response(app['id'],self.profile.id,status=SubmissionStatus.INTERVIEW_REQUESTED,
            response='Fixture: Please choose an interview time',evidence='Synthetic reviewed interview invitation',
            confirmed_by='Synthetic reviewer',confirmed=True,next_action='Choose a time')
        _,updated=self.workbook()
        self.assertEqual(updated['Applications'].max_row,2)
        self.assertEqual(updated['Applications']['L2'].value,'Interview Requested')
        self.assertNotEqual(updated['Applications']['L2'].value,'Offer Received')
        self.assertEqual(updated['Applications']['O2'].value,'Choose a time')
        with self.engine.db.connect() as connection:
            history=connection.execute('SELECT status,evidence FROM submission_history WHERE application_id=? ORDER BY id',(app['id'],)).fetchall()
        self.assertEqual([r[0] for r in history],[SubmissionStatus.SUBMITTED.value,'Interview Requested'])
        self.assertEqual(self.engine.db.application(app['id'],self.profile.id)['status'],'NEEDS_REVIEW')

    def test_duplicate_and_unconfirmed_submissions_are_rejected(self):
        app=self.prepare()
        with self.assertRaises(ValueError):self.submit(app,confirmed=False)
        with self.assertRaises(ValueError):self.submit(app,submitted_at='2099-01-01T00:00:00+00:00')
        self.submit(app)
        with self.assertRaises(ValueError):self.submit(app)

    def test_unreviewed_messages_and_interview_to_offer_shortcuts_cannot_overwrite(self):
        app=self.prepare();self.submit(app)
        arguments=dict(status=SubmissionStatus.OFFER,response='Interview invitation',evidence='Fixture',confirmed_by='Reviewer')
        with self.assertRaises(ValueError):self.engine.db.record_application_response(app['id'],self.profile.id,**arguments)
        with self.assertRaises(ValueError):self.engine.db.record_application_response(app['id'],self.profile.id,confirmed=True,**arguments)
        self.assertEqual(self.engine.db.tracker_data(self.profile.id)[1][0]['status'],SubmissionStatus.SUBMITTED.value)

    def test_submission_links_stay_pinned_to_the_documents_actually_recorded(self):
        app=self.prepare();self.submit(app);original=self.engine.document_paths(app['id'],self.profile.id)['resume']
        self.prepare(retry=True)
        _,book=self.workbook()
        self.assertEqual(book['Applications']['P2'].value,str(original))

    def test_original_discovery_source_survives_later_sources_for_same_position(self):
        batch=self.discover()
        row=self.engine.db.discovery_rows(batch,self.profile.id)[0]
        app_id,_=self.engine.db.create_application_for_job(self.profile.id,row['job_id'])
        self.submit({'id':app_id})
        self.discover([job().model_copy(update={'source':'lever','source_id':'synthetic-later-source'})])
        _,book=self.workbook()
        self.assertEqual(book['Applications']['G2'].value,'ashby')
        self.assertEqual(book['Discovered Jobs'].max_row,2)

    def test_other_applicant_cannot_read_or_update_submission(self):
        app=self.prepare();self.submit(app)
        other=profile('Other Applicant',str(uuid4()))
        source=self.home/'other.md';source.write_text(fixtures.BANK.replace('Example Applicant','Other Applicant'),encoding='utf-8')
        import_bank(self.engine.workspace,self.engine.db,other,source,'Fixture reviewer')
        self.assertEqual(self.engine.db.tracker_data(other.id)[1],[])
        with self.assertRaises(ValueError):
            self.engine.db.record_application_response(app['id'],other.id,status='Rejected',response='Fixture',evidence='Fixture',confirmed_by='Reviewer',confirmed=True)

    def test_locked_destination_and_failed_save_preserve_workbook_and_database(self):
        self.discover();path,book=self.workbook();book.close()
        baseline=hashlib.sha256(path.read_bytes()).hexdigest()
        with patch('ai_job_engine.documents.os.replace',side_effect=PermissionError('Fixture workbook locked')):
            with self.assertRaises(PermissionError):export_excel(self.engine.workspace,self.engine.db,self.profile.id)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),baseline)
        self.assertEqual(list(path.parent.glob('*.tmp.xlsx')),[])
        with patch('ai_job_engine.documents.Workbook.save',side_effect=OSError('Fixture disk full')):
            with self.assertRaises(OSError):export_excel(self.engine.workspace,self.engine.db,self.profile.id)
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),baseline)
        self.assertTrue(export_excel(self.engine.workspace,self.engine.db,self.profile.id).exists())

    def test_formula_text_is_literal_and_not_executable(self):
        self.discover([job().model_copy(update={'company':'=1+1'})])
        _,book=self.workbook();cell=book['Discovered Jobs']['B2']
        self.assertEqual(cell.data_type,'s');self.assertEqual(cell.value,"'=1+1")

    def test_schema3_migration_has_a_verified_rollback_copy_and_preserves_rows(self):
        self.discover()
        with self.engine.db.connect() as connection:
            original=connection.execute('SELECT * FROM jobs').fetchall()
            connection.execute('DROP TABLE submission_history');connection.execute('DROP TABLE confirmed_submissions')
            connection.execute('PRAGMA user_version=3')
        self.engine.db.initialize()
        backups=list(self.engine.workspace.root.glob('*.schema3-*.backup'));self.assertEqual(len(backups),1)
        with closing(sqlite3.connect(backups[0])) as connection:self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0],3)
        with self.engine.db.connect() as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0],9)
            self.assertEqual(connection.execute('SELECT * FROM jobs').fetchall(),original)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM confirmed_submissions').fetchone()[0],0)


if __name__=='__main__':unittest.main()
