import base64
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import unittest
from unittest.mock import patch

from ai_job_engine.application_queue import duplicate_reason
from ai_job_engine.email_confirmation import (GmailConfirmationMailbox, check_confirmations, confirmation_candidates, match_confirmation,
    pending_reports, record_reported_confirmation, review_confirmation_email)
from ai_job_engine.gmail import GmailClient, GmailError
from ai_job_engine.models import SubmissionStatus
from ai_job_engine.providers import DemoWriter
from test_employer_confirmation import PNG
import test_engine as fixtures


class Mail:
    provider = 'gmail'

    def __init__(self, messages=()):
        self.messages = messages

    def confirmations(self, application, report, recipient):
        return self.messages


class ConfirmationEmailTests(unittest.TestCase):
    setUp = fixtures.EngineTests.setUp

    def report(self, *, title='Data Engineer', requisition='1234567', company='Example Employer', board='example'):
        app = self.prepared(title=title,requisition=requisition,company=company,board=board)
        report = self.engine.db.report_manual_submission(app['id'],self.profile.id)
        return app, report

    def prepared(self, *, title='Data Engineer', requisition='1234567', company='Example Employer', board='example'):
        job = fixtures.JOB.model_copy(update={'company':company,'title':title,
            'url':f'https://job-boards.greenhouse.io/{board}/jobs/{requisition}'})
        app = self.engine.prepare(self.profile.id,job,writer=DemoWriter())
        self.engine.approve(app['id'],self.profile.id,'Fixture reviewer')
        return app

    def message(self, *, body='We received your application.\nEmployer: Example Employer\nPosition: Data Engineer',
                subject='Application received', sender='greenhouse.io', recipient=None, authentication=True, days=0):
        stamp = datetime.now(timezone.utc)+timedelta(days=days)
        fields = {'From':'no-reply@'+sender,'To':recipient or self.profile.email,'Date':format_datetime(stamp),
                  'Subject':subject,'Message-ID':'<fixture-message@example.test>'}
        if authentication:
            fields['Authentication-Results'] = f'mx.google.com; dkim=pass header.i=@{sender}; dmarc=pass header.from={sender}'
        return {'id':'ephemeral-mail-id','labelIds':['INBOX'],'internalDate':str(int(stamp.timestamp()*1000)),
                'payload':{'mimeType':'text/plain','headers':[{'name':k,'value':v} for k,v in fields.items()],
                           'body':{'data':base64.urlsafe_b64encode(body.encode()).decode()}}}

    def test_exact_receipt_is_idempotent_and_exports_minimal_evidence(self):
        app,report = self.report()
        owner,db = self.profile.id,self.engine.db
        before = db.application(app['id'],owner)
        message = self.message()
        result = check_confirmations(self.engine,owner,Mail([message,message]))
        self.assertEqual((result['checked'],result['confirmed'],result['review']),(1,1,0))
        self.assertFalse(result['export_pending'])
        self.assertEqual(check_confirmations(self.engine,owner,Mail([message]))['confirmed'],0)
        self.assertEqual(db.application(app['id'],owner),before)
        self.assertIsNone(db.submission_attempt(app['id'],owner))
        with db.connect() as c:
            receipt = c.execute('SELECT * FROM confirmed_submissions').fetchone()
            evidence = c.execute('SELECT evidence FROM submission_history').fetchone()[0]
        self.assertEqual(receipt['application_id'],app['id'])
        self.assertEqual(receipt['document_run_id'],report['document_run_id'])
        self.assertTrue(json.loads(evidence)['aligned_dkim_dmarc'])
        for private in (message['id'],self.profile.email,'fixture-message@example.test','We received your application'):
            self.assertNotIn(private,evidence)
        from openpyxl import load_workbook
        workbook = load_workbook(next(self.engine.workspace.path('exports').glob('*.xlsx')), read_only=True)
        try:
            rows = list(workbook['Applications'].values)
            self.assertTrue(any('Data Engineer' in row and SubmissionStatus.SUBMITTED.value in row for row in rows))
        finally:
            workbook.close()

    def test_prepared_receipt_confirms_original_without_a_report(self):
        app = self.prepared()
        owner, db = self.profile.id, self.engine.db
        before = db.application(app['id'], owner)
        self.assertEqual(pending_reports(self.engine, owner), [])
        self.assertEqual(check_confirmations(self.engine, owner, Mail([self.message(days=-1)]))['confirmed'], 0)
        counts = check_confirmations(self.engine, owner, Mail([self.message(), self.message()]))
        self.assertEqual((counts['checked'], counts['confirmed'], counts['review']), (1,1,0))
        self.assertFalse(counts['export_pending'])
        self.assertEqual(check_confirmations(self.engine, owner, Mail([self.message()]))['confirmed'], 0)
        self.assertEqual(db.application(app['id'], owner), before)
        self.assertIsNone(db.submission_attempt(app['id'], owner))
        with db.connect() as conn:
            self.assertIsNone(db._report_for(conn, owner, before['job_id']))
            receipt = conn.execute('SELECT * FROM confirmed_submissions').fetchone()
            self.assertEqual((receipt['application_id'], receipt['document_run_id']), (app['id'], before['latest_run_id']))
            self.assertEqual(receipt['confirmation_type'], 'Employer-confirmed manual application')
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM submission_history').fetchone()[0], 1)
        from openpyxl import load_workbook
        workbook = load_workbook(next(self.engine.workspace.path('exports').glob('*.xlsx')), read_only=True)
        try:
            self.assertEqual(sum(app['id'] in row for row in workbook['Applications'].values),1)
        finally:
            workbook.close()

    def test_closed_handoff_receipt_check_is_exact_and_read_only(self):
        from ai_job_engine.email_confirmation import check_unsubmitted_recovery_receipts

        owner, db = self.profile.id, self.engine.db
        app = self.prepared()
        app = db.application(app['id'],owner)
        session, _ = db.start_employer_session(owner,app['id'],app['latest_run_id'],app['url'],
            {'manual_control_intent':True,'human_handoff':{'application_stages_observed':0}})
        db.release_missing_employer_session(session,{'requeue':False,'submission_uncertain':True})
        before = db.employer_session(session['id'],owner)
        self.assertEqual(confirmation_candidates(self.engine,owner),[])
        self.assertEqual(check_unsubmitted_recovery_receipts(self.engine,owner,app['id'],session['id'],
                         Mail([self.message()])),(True,1))
        self.assertEqual(check_unsubmitted_recovery_receipts(self.engine,owner,app['id'],session['id'],
                         Mail([self.message(body='We received your application.\nEmployer: Another Company\nPosition: Data Engineer')])),(False,1))
        self.assertEqual(db.employer_session(session['id'],owner),before)
        with self.assertRaises(ValueError):
            db.confirm_unsubmitted_recovery(app['id'],owner,session['id'],confirmed=False,receipt_check='Fixture')
        with self.assertRaises(ValueError):
            db.confirm_unsubmitted_recovery(app['id'],owner,'stale-session',confirmed=True,receipt_check='Fixture')
        details = json.loads(before['details_json'])
        details['human_handoff']['application_stages_observed'] = 1
        with db.connect(transaction=True) as conn:
            conn.execute('UPDATE employer_sessions SET details_json=? WHERE id=?',(json.dumps(details),session['id']))
            self.assertIsNone(db.unsubmitted_recovery_candidate(conn,app['id'],owner))
        with self.assertRaises(ValueError):
            db.confirm_unsubmitted_recovery(app['id'],owner,session['id'],confirmed=True,receipt_check='Fixture')

    def test_late_historical_receipt_returns_a_restored_record_to_history(self):
        from threading import Thread
        from ai_job_engine.dashboard_workflow import DashboardWorkflow
        from ai_job_engine.database import now

        app = self.prepared()
        owner, db, ws = self.profile.id, self.engine.db, self.engine.workspace
        boundary = now()
        ws.save_settings(ws.settings().model_copy(update={'operational_since': boundary}))
        db.save_queue_note(owner, 'job:'+app['job_id'], job_id=app['job_id'],
                           details={'operational_restored_for': boundary})
        with patch.object(Thread, 'start'):
            dashboard = DashboardWorkflow(self.engine,owner)
        self.addCleanup(dashboard.mail.close)
        self.addCleanup(dashboard.browser.shutdown)
        self.addCleanup(dashboard.work.shutdown)
        self.assertEqual([row['application_id'] for row in dashboard.applications_state()['rows']], [app['id']])
        self.assertEqual(check_confirmations(self.engine, owner, Mail([self.message()]))['confirmed'], 1)
        dashboard.invalidate_views()
        self.assertEqual(dashboard.state()['counts']['Applied'], 0)
        self.assertEqual(dashboard.applications_state()['rows'], [])
        row, = dashboard.applications_state(history=True)['rows']
        self.assertEqual((row['application_id'],row['display_status']), (app['id'],'Applied'))
        self.assertTrue(duplicate_reason(self.engine, owner, app['job_id']))

    def test_ambiguous_prepared_email_holds_until_applicant_review(self):
        app = self.prepared()
        owner, db = self.profile.id, self.engine.db
        row, scope = confirmation_candidates(self.engine, owner)[0]
        ambiguous = self.message(body='We received your application.\nEmployer: Example Employer')
        result = check_confirmations(self.engine, owner, Mail([ambiguous]))
        self.assertEqual((result['confirmed'],result['review']), (0,1))
        self.assertEqual(check_confirmations(self.engine, owner, Mail([ambiguous]))['review'], 0)
        self.assertTrue(db.has_email_confirmation_hold(app['id'], owner))
        digest = match_confirmation(ambiguous,row,scope,self.profile.email)['message_id_sha256']
        with self.assertRaisesRegex(ValueError, 'Check the original'):
            review_confirmation_email(self.engine, owner, app['id'], digest)
        review_confirmation_email(self.engine, owner, app['id'], digest, witnessed=True)
        with db.connect() as conn:
            self.assertEqual(conn.execute('SELECT confirmed_by FROM confirmed_submissions').fetchone()[0],
                             'Applicant-reviewed employer confirmation email')

    def test_form_and_protected_attempt_keep_distinct_receipt_windows(self):
        app = self.prepared()
        owner, db = self.profile.id, self.engine.db
        _, scope = confirmation_candidates(self.engine, owner)[0]
        session, _ = db.start_employer_session(owner, app['id'], scope['document_run_id'], scope['destination'], {})
        self.assertEqual(confirmation_candidates(self.engine, owner), [])
        db.update_employer_session(session['id'], owner, 'READY_FOR_REVIEW', 'Synthetic prepared form', {})
        self.assertEqual(len(confirmation_candidates(self.engine, owner)), 1)
        attempt = db.claim_submission_attempt(app['id'], owner, session['id'], scope['document_run_id'], scope['destination'], 'fixture', 'Fixture reviewer')
        db.mark_submission_unknown(app['id'], owner)
        self.assertEqual(check_confirmations(self.engine, owner, Mail([self.message(days=-1)]))['confirmed'], 0)
        self.assertEqual(db.submission_attempt(app['id'], owner)['state'], 'UNKNOWN')
        self.assertTrue(duplicate_reason(self.engine,owner,app['job_id']))
        result = check_confirmations(self.engine,owner,Mail([self.message()]))
        self.assertEqual((result['checked'],result['confirmed']), (1,1))
        saved = db.submission_attempt(app['id'],owner)
        self.assertEqual((saved['id'],saved['state'],saved['document_run_id']),
                         (attempt['id'],'CONFIRMED',scope['document_run_id']))
        self.assertEqual(check_confirmations(self.engine,owner,Mail([self.message()]))['confirmed'],0)

    def test_aligned_direct_sender_uses_registered_website_for_exact_board(self):
        owner = self.profile.id
        self.prepared()
        message = self.message(sender='exampleemployer.com',subject='Thank you for applying to Example Employer',
            body="Thanks for your interest in Example Employer.\nWe've received your application for the\nData Engineer.")
        path = self.engine.workspace.path('career_sites.json')
        for board in ('other-board','example'):
            with self.subTest(board=board):
                path.write_text(json.dumps({'Example Employer':['https://www.exampleemployer.com/careers',
                    f'https://job-boards.greenhouse.io/{board}']}),encoding='utf-8')
                app,scope = confirmation_candidates(self.engine,owner)[0]
                matched = match_confirmation(message,app,scope,self.profile.email)
                self.assertEqual(matched['exact'],board=='example')
                self.assertTrue(matched['review_confirmable'])
        missing = self.message(sender='exampleemployer.com', authentication=False)
        self.assertIsNone(match_confirmation(missing,app,scope,self.profile.email))
        lookalike = self.message(sender='exampleemployer.net')
        self.assertFalse(match_confirmation(lookalike,app,scope,self.profile.email)['exact'])

    def test_conditional_future_decisions_keep_an_explicit_receipt(self):
        owner = self.profile.id
        self.prepared()
        app,scope = confirmation_candidates(self.engine,owner)[0]
        receipt = 'We received your application.\nEmployer: Example Employer\nPosition: Data Engineer\n'
        for text in ('If you are not selected, you will receive an update.',
                     'Should you be not shortlisted, we will let you know.',
                     'If we decide not to move forward, we will contact you.',
                     'In the event that your application is unsuccessful, you will be notified.',
                     'If another candidate accepts our offer, we will not be moving forward with your application.'):
            with self.subTest(text=text):
                self.assertTrue(match_confirmation(self.message(body=receipt+text),app,scope,self.profile.email)['exact'])
        for text in ('If you are not selected, you will receive an update. We are not moving forward.',
                     'If you have any questions, please contact us. We have decided not to move forward.',
                     'We are not moving forward. If you apply again, we will review your application.'):
            with self.subTest(text=text):
                self.assertIsNone(match_confirmation(self.message(body=receipt+text),app,scope,self.profile.email))

    def test_periodic_check_runs_for_prepared_applications_at_fifteen_minutes(self):
        from ai_job_engine.dashboard_settings import DashboardMail

        self.prepared()
        owner = self.profile.id
        self.assertFalse(pending_reports(self.engine, owner))
        workspace = self.engine.workspace
        workspace.save_settings(workspace.settings().model_copy(update={'email_confirmation_auto_check': True}))
        mail = DashboardMail(self.engine, owner)
        try:
            with patch.object(mail,'status',return_value={'connected':True}), patch.object(mail,'_start') as start:
                with patch('ai_job_engine.dashboard_settings.monotonic',side_effect=[0, 899, 900]):
                    for _ in range(3):
                        mail.tick()
                self.assertEqual(start.call_count,2)
        finally:
            mail.close()

    def test_same_title_requires_exact_requisition_for_automatic_confirmation(self):
        chosen = self.prepared(requisition='1234567')
        other = self.prepared(requisition='2345678')
        owner = self.profile.id
        counts = check_confirmations(self.engine, owner, Mail([self.message()]))
        self.assertEqual((counts['confirmed'], counts['review']), (0,2))
        exact = self.message(body='We received your application.\nEmployer: Example Employer\nRequisition: 1234567')
        counts = check_confirmations(self.engine, owner, Mail([exact]))
        self.assertEqual(counts['confirmed'], 1)
        with self.engine.db.connect() as conn:
            rows = conn.execute('SELECT application_id FROM confirmed_submissions').fetchall()
        self.assertEqual([row[0] for row in rows], [chosen['id']])
        self.assertFalse(self.engine.db.has_email_confirmation_hold(other['id'], owner))

    def test_generic_and_requisition_only(self):
        app,report = self.report()
        generic = self.message(body='We received your application.\nEmployer: Example Employer')
        result = check_confirmations(self.engine,self.profile.id,Mail([generic]))
        self.assertEqual((result['confirmed'],result['review']),(0,1))
        self.assertEqual(len(pending_reports(self.engine,self.profile.id)),1)
        exact = self.message(body='Your application has been received.\nEmployer: Example Employer\nRequisition: 1234567')
        self.assertTrue(match_confirmation(exact,app,report,self.profile.email)['exact'])

    def test_regional_greenhouse_receipt_matches_exact_role_and_employer(self):
        title = 'Senior Software Engineer, Platform'
        app,report = self.report(company='Northwind',board='northwind',title=title,requisition='1000000003')
        exact = {'body':f'We have received your application for our {title} role.',
                 'subject':'Thank you for your interest in joining Northwind',
                 'sender':'us.greenhouse-mail.io'}
        for changes in (
            {'subject':'Thank you for your interest in joining Other Employer',
             'body':f'We have received your application for our {title} role. Northwind was mentioned in a footer.'},
            {'body':'We have received your application for our Junior Software Engineer, Platform role.'},
            {'recipient':'someone@example.test'},
            {'body':f'Thank you for your interest in the {title} role.'},
            {'authentication':False},
            {'body':exact['body']+' https://job-boards.greenhouse.io/northwind/jobs/8754321'},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(match_confirmation(self.message(**{**exact,**changes}),app,report,self.profile.email))
        lookalike = self.message(**{**exact,'sender':'us.greenhouse-mail.io.example.test'})
        result = match_confirmation(lookalike,app,report,self.profile.email)
        self.assertFalse(result['exact'])
        self.assertFalse(result['review_confirmable'])
        message = self.message(**exact)
        self.assertEqual(check_confirmations(self.engine,self.profile.id,Mail([message]))['confirmed'],1)
        self.assertEqual(check_confirmations(self.engine,self.profile.id,Mail([message]))['checked'],0)

    def platform_message(self, *, sender, body, subject='Application confirmation', html=False, **changes):
        message = self.message(body=body, subject=subject, sender=sender.split('@')[1], **changes)
        if html:
            message['payload']['mimeType'] = 'text/html'
        next(field for field in message['payload']['headers'] if field['name']=='From')['value'] = sender
        return message

    def test_platform_receipt_formats_match_prepared_postings(self):
        app = self.prepared()
        _, scope = confirmation_candidates(self.engine, self.profile.id)[0]
        cases = (
            ('https://jobs.smartrecruiters.com/Example/744000100000000-data-engineer', 'notification@smartrecruiters.com',
             'Thank you for applying to Example Employer',
             '<p>Thank you for your interest in the <strong>Data Engineer</strong> position at Example Employer. '
             'Our hiring team will review your application.</p><a href="https://jobs.smartrecruiters.com/portal/example/application?test=fixture">'
             '<strong>Access My Application</strong></a>', 'Application review with tracking link'),
            ('https://job-boards.greenhouse.io/example/jobs/1234567', 'no-reply@us.greenhouse-mail.io',
             'Thank you for your interest in joining Example Employer', 'We have your application.\nPosition: Data Engineer',
             'Explicit receipt'),
            ('https://jobs.lever.co/example/8b7e9153-d535-4068-9559-ce478a1b9a66/apply', 'no-reply@hire.lever.co',
             'Application confirmation', 'Thanks for submitting your application.\nEmployer: Example Employer\nRole: Data Engineer',
             'Thanks for submitting'),
            ('https://jobs.ashbyhq.com/example/8b7e9153-d535-4068-9559-ce478a1b9a66/application', 'no-reply@ashbyhq.com',
             'Application confirmation', 'Your application for the Data Engineer role was received.\nCompany: Example Employer',
             'Explicit receipt'),
            ('https://example.wd5.myworkdayjobs.com/en-US/Careers/job/New-York/Data-Engineer_REQ-123/apply',
             'example@myworkday.com', 'Application confirmation',
             'You have successfully applied for the Data Engineer position at Example Employer.', 'Explicit receipt'),
            ('https://apply.workable.com/example/j/ABC123/apply/', 'noreply@candidates.workablemail.com',
             'Application confirmation', 'We received your application for the position of Data Engineer.\nCompany: Example Employer',
             'Explicit receipt'),
        )
        for destination, sender, subject, body, acknowledgment in cases:
            with self.subTest(sender=sender):
                candidate = {**app, 'verified_destination': destination}
                message = self.platform_message(sender=sender, subject=subject, body=body, html=body.startswith('<'))
                result = match_confirmation(message, candidate, scope, self.profile.email)
                self.assertIsNotNone(result)
                self.assertTrue(result['exact'])
                self.assertEqual(result['acknowledgment_format'], acknowledgment)
                self.assertNotIn('test=fixture', json.dumps(result))
                unauthenticated = self.platform_message(sender=sender, subject=subject, body=body,
                                                        html=body.startswith('<'), authentication=False)
                self.assertIsNone(match_confirmation(unauthenticated, candidate, scope, self.profile.email))

    def test_tracking_receipt_requires_completed_application_evidence_and_binding(self):
        app = self.prepared()
        _, scope = confirmation_candidates(self.engine, self.profile.id)[0]
        route = 'https://jobs.smartrecruiters.com/example/744000100000000-data-engineer'
        candidate = {**app, 'verified_destination': route}
        body = ('<p>Thank you for your interest in the Data Engineer position at Example Employer. Our team will review your application.</p>'
                '<a href="https://jobs.smartrecruiters.com/portal/example/application?test=fixture">Access My Application</a>')
        template = {'body': body, 'sender': 'notification@smartrecruiters.com', 'html': True,
                    'subject': 'Thank you for applying to Example Employer'}
        for changes in (
            {'body': body.split('<a')[0].replace('Our team will review your application.', '')},
            {'body': body.replace('will review your application', 'invites you to apply')},
            {'body': body.replace('Data Engineer', 'Senior Data Engineer')},
            {'body': body.replace('position at Example Employer', 'position at Other Employer')},
            {'body': body + 'We will not be moving forward.'},
            {'body': body + 'Your application has not yet been submitted. Please complete your application.'},
            {'body': body + f'<a href="{route.replace("/example/", "/other/")}">Public job posting</a>'},
            {'subject': 'Interview invitation'},
            {'subject': 'Job alert: Thank you for applying to Example Employer'},
            {'subject': 'Verify your application to Example Employer'},
            {'subject': 'Thank you for applying to Other Employer'},
            {'sender': 'notification@smartrecruiters.com.example.test'},
            {'days': -1},
        ):
            with self.subTest(changes=changes):
                message = self.platform_message(**{**template, **changes})
                self.assertIsNone(match_confirmation(message, candidate, scope, self.profile.email))
        message = self.platform_message(**template)
        self.assertIsNone(match_confirmation(message, app, scope, self.profile.email))
        no_portal = self.platform_message(**{**template, 'body': body.split('<a')[0]})
        self.assertTrue(match_confirmation(no_portal, candidate, scope, self.profile.email)['exact'])
        ambiguous = match_confirmation(message, candidate, scope, self.profile.email, title_unique=False)
        self.assertFalse(ambiguous['exact'])
        self.assertEqual(ambiguous['identity'], 'exact role')

    def test_direct_receipts_require_matching_platform_and_exact_requisition_when_present(self):
        app = self.prepared()
        _, scope = confirmation_candidates(self.engine, self.profile.id)[0]
        target = 'https://example.wd5.myworkdayjobs.com/Careers/job/Data-Engineer_REQ-123'
        candidate = {**app, 'verified_destination': target}
        message = {'sender': 'example@myworkday.com', 'body': 'Your application was received.\nEmployer: Example Employer'}
        wrong_tenant = self.platform_message(**{**message, 'sender': 'other@myworkday.com',
                                               'body': message['body']+'\nRequisition: REQ-123'})
        self.assertFalse(match_confirmation(wrong_tenant, candidate, scope, self.profile.email)['exact'])
        for suffix in ('\nRequisition: REQ-789', '\n' + target.replace('example.wd5', 'other.wd5')):
            with self.subTest(suffix=suffix):
                receipt = self.platform_message(**{**message, 'body':message['body']+suffix})
                self.assertIsNone(match_confirmation(receipt, candidate, scope, self.profile.email))
        receipt = self.platform_message(**{**message, 'body':message['body']+'\n'+target+'/apply?source=fixture'})
        match = match_confirmation(receipt, candidate, scope, self.profile.email, title_unique=False)
        self.assertTrue(match['exact'])
        self.assertEqual(match['identity'], 'requisition')

    def test_titles_normalize_equivalent_formatting_and_require_evidence_for_shortening(self):
        app = self.prepared(title='Senior Engineer II, Data (NYC BASED)')
        _, scope = confirmation_candidates(self.engine, self.profile.id)[0]
        for title, expected in (('Sr. Data Engineer 2', 'exact role'), ('Data Engineer', 'shortened role'),
                                ('Junior Data Engineer II', None), ('Senior Data Engineer III', None),
                                ('Senior Data Analyst II', None), ('Senior Data Engineer II (Boston based)', None)):
            with self.subTest(title=title):
                body = f'Thank you for your application.\nCompany: Example Employer\nPosition: {title}'
                result = match_confirmation(self.message(body=body), app, scope, self.profile.email)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result['identity'], expected)
                    self.assertEqual(result['exact'], expected == 'exact role')
        body = 'Thank you for your application.\nCompany: Example Employer\nRole: Data Engineer\nRequisition: 1234567'
        self.assertTrue(match_confirmation(self.message(body=body), app, scope, self.profile.email)['exact'])

    def test_employer_or_role_may_be_omitted_when_an_official_posting_link_binds_both(self):
        app = self.prepared()
        _, scope = confirmation_candidates(self.engine, self.profile.id)[0]
        body = f'Thank you for your application.\n{scope["destination"]}\n'
        receipt = self.message(body=body, subject='Application confirmation')
        matched = match_confirmation(receipt, app, scope, self.profile.email, title_unique=False)
        self.assertTrue(matched['exact'])
        self.assertIn('Official posting link matched', matched['matched_evidence'])
        misleading = self.message(body=body+'Employer: Other Employer')
        disputed = match_confirmation(misleading, app, scope, self.profile.email)
        self.assertFalse(disputed['exact'])
        self.assertFalse(disputed['review_confirmable'])
        direct = {**app, 'verified_destination': 'https://careers.example-employer.com/jobs/data-engineer'}
        receipt = self.message(body='Your application is under review.\nPosition: Data Engineer',
                               subject='Thank you for your application', sender='example-employer.com')
        self.assertTrue(match_confirmation(receipt, direct, scope, self.profile.email)['exact'])
        receipt = self.message(body='We are reviewing your application.\nPosition: Data Engineer',
                               subject='Application status update', sender='careers.example-employer.com')
        self.assertIsNone(match_confirmation(receipt, direct, scope, self.profile.email))

    def test_gmail_authentication_variants_and_partial_provenance_review(self):
        app = self.prepared()
        _, scope = confirmation_candidates(self.engine, self.profile.id)[0]
        cases = (
            ('mx.google.com; DKIM = pass header.i="notifications@greenhouse.io"; DMARC = pass header.from="greenhouse.io"', True),
            ('mx.google.com; dkim=pass header.d=greenhouse.io; dmarc=none header.from=greenhouse.io', False),
            ('mx.google.com; dkim=pass header.d=greenhouse.io; dmarc=fail header.from=greenhouse.io', None),
            ('mx.google.com; dkim=pass header.d=unrelated.com; dmarc=fail header.from=greenhouse.io', None),
        )
        for auth, expected in cases:
            with self.subTest(expected=expected, auth=auth):
                receipt = self.message()
                next(field for field in receipt['payload']['headers'] if field['name']=='Authentication-Results')['value'] = auth
                result = match_confirmation(receipt, app, scope, self.profile.email)
                if expected is None:
                    self.assertIsNone(result)
                else:
                    self.assertEqual(result['exact'], expected)
                    self.assertEqual(result['review_confirmable'], expected)
        duplicate = self.message()
        duplicate['payload']['headers'].append(duplicate['payload']['headers'][-1].copy())
        self.assertIsNone(match_confirmation(duplicate, app, scope, self.profile.email))

    def test_ambiguous_title_from_shared_sender_never_confirms_either_employer(self):
        self.prepared(company='North Company', board='north', requisition='1234567')
        self.prepared(company='South Company', board='south', requisition='2345678')
        receipt = self.message(body='Thank you for your application.\nPosition: Data Engineer')
        counts = check_confirmations(self.engine, self.profile.id, Mail([receipt]))
        self.assertEqual((counts['confirmed'], counts['review']), (0,2))
        self.assertEqual(counts['receipt_messages'], 1)
        self.assertEqual(counts['diagnostics']['comparisons'], 2)

    def test_verified_subsidiary_receipt_uses_parent_and_exact_tenant_from_prepared_observation(self):
        from ai_job_engine.models import DiscoveredJob

        owner, db = self.profile.id, self.engine.db
        posting = '5f936815-2a7d-4339-8fb6-bc2ecb4741a1'
        url = f'https://jobs.lever.co/examplegroup/{posting}'
        title = 'Senior Data Engineer'
        preparation = fixtures.JOB.model_copy(update={'company':'Example Brand', 'title':title, 'url':url+'/apply'})
        app = self.engine.prepare(owner, preparation, writer=DemoWriter())
        self.engine.approve(app['id'], owner, 'Fixture reviewer')
        observed = DiscoveredJob(source='lever', source_id=posting, board='examplegroup', company='Example Brand',
                                 title=title, description=preparation.description, job_url=url, apply_url=url+'/apply',
                                 fetched_at=datetime.now(timezone.utc), provenance={'official_verification':'Exact posting found'})
        with db.connect(transaction=True) as conn:
            conn.execute('UPDATE jobs SET company=? WHERE id=?', ('Example Group', app['job_id']))
            conn.execute('INSERT INTO job_observations VALUES (?,?,?,?,?)',
                         ('brand-posting', app['job_id'], 'fixture', observed.model_dump_json(), observed.fetched_at.isoformat()))
            conn.execute("UPDATE runs SET configuration_json=json_set(configuration_json,'$.source_observation_id','brand-posting') "
                         'WHERE id=(SELECT latest_run_id FROM applications WHERE id=?)', (app['id'],))
        candidate, scope = confirmation_candidates(self.engine, owner)[0]
        self.assertEqual((candidate['company'], candidate['recruiting_names']), ('Example Brand', ('Example Group',)))

        def receipt(role=title, *, body_suffix='', dkim='hire.lever.co', dmarc='lever.co'):
            message = self.message(sender='hire.lever.co', subject='Thank you for your application to Example Group',
                                   body=f'We received your application for {role}, and we appreciate your interest. '
                                        f'If you are not selected for this position, please visit our careers site. {body_suffix}')
            next(field for field in message['payload']['headers'] if field['name']=='Authentication-Results')['value'] = (
                f'mx.google.com; dkim=pass header.i=@{dkim}; dmarc=pass header.from={dmarc}')
            return message

        with db.connect(transaction=True) as conn:
            conn.execute('UPDATE jobs SET company=? WHERE id=?', ('Example Brand', app['job_id']))
        account_only, account_scope = confirmation_candidates(self.engine, owner)[0]
        self.assertEqual((account_only['recruiting_names'], account_only['recruiting_account']), ((), 'examplegroup'))
        self.assertTrue(match_confirmation(receipt(), account_only, account_scope, self.profile.email)['exact'])
        with db.connect(transaction=True) as conn:
            conn.execute('UPDATE jobs SET company=? WHERE id=?', ('Example Group', app['job_id']))

        short = match_confirmation(receipt('Data Engineer'), candidate, scope, self.profile.email)
        self.assertFalse(short['exact'])
        self.assertTrue(short['review_confirmable'])
        exact = match_confirmation(receipt('Data Engineer', body_suffix=f'Requisition: {posting}'), candidate, scope, self.profile.email)
        self.assertTrue(exact['exact'])
        for observed in (receipt(body_suffix='You were not selected.'), receipt('Junior Data Engineer')):
            self.assertIsNone(match_confirmation(observed, candidate, scope, self.profile.email))
        for observed in (receipt(dkim='mailgun.org'), receipt(dmarc='unrelated.example')):
            weak = match_confirmation(observed, candidate, scope, self.profile.email)
            self.assertTrue(weak is None or not weak['exact'])
        competing = match_confirmation(receipt(), candidate, scope, self.profile.email, title_unique=False)
        self.assertFalse(competing['exact'])
        self.assertEqual(check_confirmations(self.engine, owner, Mail([receipt(), receipt()]))['confirmed'], 1)
        self.assertEqual(check_confirmations(self.engine, owner, Mail([receipt()]))['confirmed'], 0)



    def test_same_title_and_legal_name_alias_require_requisition(self):
        self.prepared(company='Example Employer, Inc.', requisition='1234567')
        self.prepared(company='Example Employer LLC', requisition='2345678')
        receipt = self.message(subject='Thank you for your interest in joining Example Employer',
            body='We received your application for our Data Engineer role.', sender='us.greenhouse-mail.io')
        result = check_confirmations(self.engine,self.profile.id,Mail([receipt]))
        self.assertEqual((result['confirmed'], result['review']), (0,2))
        other = self.message(subject='Thank you for your interest in joining Example Employer Studios',
            body='We received your application for our Data Engineer role.', sender='us.greenhouse-mail.io')
        result = check_confirmations(self.engine,self.profile.id,Mail([other]))
        self.assertEqual((result['confirmed'], result['review']), (0,0))
        self.assertEqual(result['diagnostics']['rejected_comparisons']['Employer identity mismatch'],2)
        inc_app, scope = next(pair for pair in confirmation_candidates(self.engine,self.profile.id)
                              if pair[0]['company'].endswith('Inc.'))
        wrong_legal_form = self.message(subject='Thank you for your interest in joining Example Employer LLC',
            body='We received your application for our Data Engineer role.', sender='us.greenhouse-mail.io')
        self.assertIsNone(match_confirmation(wrong_legal_form,inc_app,scope,self.profile.email))

    def test_ambiguous_receipt_dismissal_and_applicant_confirmation(self):
        app,report = self.report()
        owner,db = self.profile.id,self.engine.db
        generic = self.message(body='We received your application.\nEmployer: Example Employer')
        self.assertEqual(check_confirmations(self.engine,owner,Mail([generic]))['review'],1)
        match = match_confirmation(generic,app,report,self.profile.email)
        digest = match['message_id_sha256']
        with self.assertRaisesRegex(ValueError,'Check the original'):
            review_confirmation_email(self.engine,owner,app['id'],digest)
        review_confirmation_email(self.engine,owner,app['id'],digest,dismiss=True)
        self.assertEqual(check_confirmations(self.engine,owner,Mail([generic]))['review'],0)
        self.assertEqual(len(pending_reports(self.engine,owner)),1)
        next_email = self.message(body='Your application was received.\nEmployer: Example Employer')
        for field in next_email['payload']['headers']:
            if field['name']=='Message-ID':
                field['value'] = '<second-fixture@example.test>'
        self.assertEqual(check_confirmations(self.engine,owner,Mail([next_email]))['review'],1)
        next_digest = match_confirmation(next_email,app,report,self.profile.email)['message_id_sha256']
        review_confirmation_email(self.engine,owner,app['id'],next_digest,witnessed=True)
        with db.connect() as conn:
            row = conn.execute('SELECT confirmed_by FROM confirmed_submissions').fetchone()
        self.assertEqual(row['confirmed_by'],'Applicant-reviewed employer confirmation email')
        self.assertFalse(pending_reports(self.engine,owner))

    def test_wrong_identity_unrelated_and_stale_mail_is_ignored(self):
        app,report = self.report()
        cases = (
            {'body':'We received your application.\nEmployer: Other Employer\nPosition: Data Engineer'},
            {'body':'We received your application.\nEmployer: Example Employer\nPosition: Senior Data Engineer'},
            {'body':'We received your application.\nEmployer: Example Employer\nRequisition: 7777777'},
            {'body':'Thank you for applying to Example Employer. We are going with other candidates.'},
            {'body':'Once your application is received, our team will review it.\nEmployer: Example Employer\nPosition: Data Engineer'},
            {'body':'Complete your profile to apply. To apply, click the link.\nEmployer: Example Employer\nPosition: Data Engineer'},
            {'subject':'Interview with Example Employer'},
            {'subject':'Job recommendations for you'},
            {'subject':'Welcome to your account'},
            {'subject':'Re: Application received'},
            {'recipient':'someone@example.test'},
            {'authentication':False},
            {'days':-1},
        )
        for values in cases:
            with self.subTest(values=values):
                self.assertIsNone(match_confirmation(self.message(**values),app,report,self.profile.email))
        self.assertFalse(match_confirmation(self.message(sender='unrelated.example'),app,report,self.profile.email)['exact'])

    def test_no_email_or_expired_access_leaves_pending_and_prevents_retry(self):
        app,report = self.report()
        owner,db = self.profile.id,self.engine.db
        self.assertEqual(check_confirmations(self.engine,owner,Mail())['confirmed'],0)
        self.assertIn('reported submission',duplicate_reason(self.engine,owner,app['job_id']))
        with self.assertRaisesRegex(ValueError,'already reported'):
            db.start_employer_session(owner,app['id'],report['document_run_id'],report['destination'],{})
        class Expired:
            def status(self):
                return {'connected':True,'email':email}
            def messages(self, query, *, seen=None):
                raise GmailError('Gmail authorization expired or was revoked.')
        email = self.profile.email
        with self.assertRaisesRegex(GmailError,'expired'):
            check_confirmations(self.engine,owner,GmailConfirmationMailbox(Expired()))
        with patch.object(Expired,'status',return_value={'connected':False,'email':''}):
            with self.assertRaisesRegex(GmailError,'Connect Gmail'):
                check_confirmations(self.engine,owner,GmailConfirmationMailbox(Expired()))
        self.assertEqual(pending_reports(self.engine,owner)[0][1],report)

    def test_manual_reconciliation_requires_exact_url_and_screenshot(self):
        app,report = self.report()
        owner = self.profile.id
        url = report['destination']+'/confirmation'
        for dest,image,witnessed in ((url,None,True),(url+'?wrong',PNG,True),(url,PNG,False)):
            with self.assertRaises(ValueError):
                record_reported_confirmation(self.engine,owner,app['id'],dest,screenshot=image,witnessed=witnessed)
        result = record_reported_confirmation(self.engine,owner,app['id'],url,screenshot=PNG,witnessed=True)
        self.assertFalse(result['export_pending'])
        self.assertFalse(pending_reports(self.engine,owner))
