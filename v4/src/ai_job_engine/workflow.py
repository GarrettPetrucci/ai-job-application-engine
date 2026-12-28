"""The single coordinator for discovery, qualification and document preparation."""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from uuid import uuid4

from .chatgpt import ChatGPTUnavailable
from .config import Workspace
from .database import Database, digest
from .documents import create_documents, export_excel, template_metadata, verify_word_layout, WORD_RENDER_LOCK
from .evidence import build_writing_brief, load_facts, retrieve
from .models import Analysis, DiscoveredJob, Draft, Issue, JobInput, Profile, Qualification, Report, SearchPreferences
from .discovery import FetchResult, PublicJobSources
from .qualification import automatically_eligible, evaluate, location_rank, select_batch
from .qualification_policy import match_category
from .providers import (ANALYSIS_VERSION, PROMPT_VERSION, DemoWriter, DeterministicAnalyzer,
                        OllamaAnalyzer, OpenAIWriter, ProviderError, configured_writer)
from .validation import VERSION, omit_rejected_optional_claims, review_writing, validate_analysis, validate_draft


class WorkerProgress(str):
    """Backward-compatible progress text with factual, in-memory GUI context."""
    def __new__(cls,text,*,stage='',employer='',title='',source='',counts=None,completed=None,total=None,prepared_application_id='',
                batch_limit=None,queue_length=None,active_workers=None,lanes=None,skip_reasons=None,discovery_complete=None,step=None,listing_id=''):
        value=super().__new__(cls,text)
        value.stage=stage;value.employer=employer;value.title=title;value.source=source
        value.counts=dict(counts or {});value.completed=completed;value.total=total
        value.prepared_application_id=prepared_application_id
        value.batch_limit=batch_limit;value.queue_length=queue_length;value.active_workers=active_workers
        value.lanes=[dict(lane) for lane in lanes] if lanes is not None else None
        value.skip_reasons=dict(skip_reasons) if skip_reasons is not None else None
        value.discovery_complete=discovery_complete
        value.step=step
        value.listing_id=listing_id
        return value


class Engine:
    def __init__(self, workspace: Workspace):
        self.workspace = workspace
        workspace.initialize()
        self.db = Database(workspace.database, workspace.environment)
        self.db.initialize()
        self._active = set()
        self._lock = threading.Lock()
        self._browser_preparation_lock = threading.RLock()
        self._discovery_active = set()
        self._worker_id = uuid4().hex

    def prepare(self, applicant_id, job: JobInput, *, retry=False, writer=None, analyzer=None, progress=lambda _: None,
                discovered_job_id=None, observation_id=None, preparation_context=None, cover_letter_only=False,
                resume_source_run_id=None, expected_failed_run=None, expected_ready_run=None, reuse_saved_draft=True):
        settings = self.workspace.settings()
        if writer is None and not settings.preparation_enabled:
            raise ValueError("Document generation is gated: verify the live provider, applicant metadata and approved resume template, then explicitly enable preparation in this environment.")
        profile = self.db.profile(applicant_id)
        template = template_metadata(self.workspace, profile)
        revision, facts = load_facts(self.workspace, self.db, applicant_id)
        writer = writer or configured_writer(self.workspace, settings)
        analyzer = analyzer or (OllamaAnalyzer(settings) if settings.analyzer == "ollama" else DeterministicAnalyzer())
        configuration = {"settings": settings.model_dump(), "writer_adapter": type(writer).__name__,
                         "analysis_adapter": type(analyzer).__name__, "prompt_version": PROMPT_VERSION,
                         "analysis_version": ANALYSIS_VERSION, "validation_version": VERSION,
                         "template_version": template["version"], "template": template,
                         "preparation_context": preparation_context or {"mode": "standard"}, "job_sha256": digest(job.description),
                         "job_snapshot": job.model_dump(), "source_observation_id": observation_id}
        if (preparation_context or {}).get('documents_first') and os.name == 'nt':
            from .browser_recovery import windows_process_info
            configuration['document_worker'] = {'pid':os.getpid(),'creation':windows_process_info(os.getpid())[0]}
        app_id, created = (self.db.create_application_for_job(applicant_id, discovered_job_id) if discovered_job_id
                           else self.db.create_application(applicant_id, job))
        from .application_queue import note_for
        note = note_for(self,applicant_id,self.db.application(app_id,applicant_id)['job_id'])
        if note and json.loads(note['details_json']).get('not_pursuing'):
            raise ValueError('This application is Not Pursuing. Explicitly Reconsider before preparing it again.')
        if not created and not retry:
            progress("Existing application found. No new run or provider request was made.")
            return self.db.application(app_id, applicant_id)
        retained_resume=None
        retained_draft=None
        reusable = None
        if expected_failed_run and reuse_saved_draft:
            failed = self.db.run(expected_failed_run, applicant_id)
            prior = json.loads(failed['configuration_json'])
            if (failed['application_id'] == app_id and failed['revision_id'] == revision
                    and prior.get('source_observation_id') == observation_id and prior.get('job_snapshot') == job.model_dump()
                    and Profile.model_validate_json(failed['profile_json']).model_dump() == profile.model_dump()
                    and failed['draft_json'] and failed['analysis_json'] and failed['selected_fact_ids_json']):
                reusable = failed
        if cover_letter_only:
            previous=self.db.application(app_id,applicant_id)
            if created or not retry or not previous['latest_run_id'] or not hasattr(writer,'write_cover_letter'):
                raise ValueError('Cover-letter-only revision requires an existing package, explicit retry and a letter-capable writer.')
            earlier=self.db.run(resume_source_run_id or previous['latest_run_id'],applicant_id)
            if earlier['application_id']!=app_id or earlier['status']!='COMPLETE' or earlier['revision_id']!=revision:
                raise ValueError('Retain a complete package with the current approved evidence before a letter-only revision.')
            old_profile=Profile.model_validate_json(earlier['profile_json'])
            if old_profile.model_dump(exclude={'writing_voice'})!=profile.model_dump(exclude={'writing_voice'}):
                raise ValueError('Applicant metadata changed; review the full package rather than silently retaining its resume.')
            retained_draft=Draft.model_validate_json(earlier['draft_json'])
            record=next((r for r in self.db.documents(earlier['id'],applicant_id) if r['kind']=='resume'),None)
            if not record or digest(self.workspace.path(record['relative_path']).read_bytes())!=record['sha256']:
                raise ValueError('The prior resume is missing or changed; no letter request was made.')
            retained_resume=record
            configuration['retained_resume']={'source_run_id':earlier['id'],'relative_path':record['relative_path'],'sha256':record['sha256']}
        configuration['document_scope']='cover_letter_only' if cover_letter_only else 'both'
        if cover_letter_only:
            configuration['prompt_version'] = getattr(writer, 'cover_letter_prompt_version', PROMPT_VERSION)
        if retry and (reuse_saved_draft or cover_letter_only) and hasattr(writer, "revision_context"):
            previous = self.db.application(app_id, applicant_id)
            if previous["latest_run_id"]:
                earlier = self.db.run(previous["latest_run_id"], applicant_id)
                writer.revision_context = {**writer.revision_context,"previous_draft": json.loads(earlier["draft_json"] or "null"),
                    "validation": json.loads(earlier["validation_json"] or "{}")}
                if cover_letter_only:
                    writer.revision_context['previous_draft']={'letter':[c.model_dump() for c in retained_draft.letter]}
                    letter_text={c.text for c in retained_draft.letter}
                    writer.revision_context['validation']['issues']=[i for i in writer.revision_context['validation'].get('issues',[]) if i.get('quote') in letter_text]
        configuration["editorial_review"] = getattr(writer,"revision_context",{}).get("editorial_review",[])
        # SQLite serializes concurrent claims; an active PREPARING state cannot restart.
        run_id = self.db.start_run(app_id, applicant_id, revision, configuration, retry=retry,
                                   profile_snapshot=profile.model_dump_json(), expected_failed_run=expected_failed_run,
                                   expected_ready_run=expected_ready_run)
        with self._lock:
            self._active.add(app_id)
        folder = self.workspace.path("applications", applicant_id, app_id, run_id)

        def stage(name, message):
            self.db.event(app_id, run_id, name, message)
            labels={'analysis':'Checking job descriptions','retrieval':'Selecting verified experience',
                'writing_brief':'Planning tailored documents','writing':'Generating cover letter' if cover_letter_only else 'Generating tailored resume and cover letter',
                'documents':'Creating application documents','layout_wait':'Waiting for document renderer','layout':'Verifying document layout'}
            progress(WorkerProgress(message,stage=labels.get(name,message),employer=job.company,title=job.title,
                counts={'preparing':1},step=name))

        try:
            stage("analysis", "Analyzing the job description")
            analysis = Analysis.model_validate_json(reusable['analysis_json']) if reusable else analyzer.analyze(job)
            validate_analysis(analysis, job.description)
            self.db.save_stage(run_id, "analysis_json", analysis.model_dump())
            stage("retrieval", "Selecting approved Career Bank projects")
            if reusable:
                approved = {fact.id: fact for fact in facts}
                selected_ids = json.loads(reusable['selected_fact_ids_json'])
                selected = [approved[fid] for fid in selected_ids if fid in approved]
            else:
                role_title = job.title if (preparation_context or {}).get('tailoring')=='role-targeted' else ''
                selected = retrieve(facts, analysis, job.description, settings.evidence_limit, role_title=role_title)
            if not selected:
                raise ValueError("No relevant approved evidence found. Review the job or Career Bank.")
            self.db.save_stage(run_id, "selected_fact_ids_json", [f.id for f in selected])
            stage("writing_brief", "Mapping employer needs to credible contributions" if cover_letter_only else "Mapping job requirements to evidence and planning the two document narratives")
            brief = build_writing_brief(job,profile,analysis,selected,getattr(writer,"employer_context",None))
            configuration["writing_brief"] = brief
            self.db.save_stage(run_id,"configuration_json",configuration)
            stage("writing", "Writing the employer-focused cover letter" if cover_letter_only else "Writing the tailored resume and cover letter")
            if reusable:
                draft = Draft.model_validate_json(reusable['draft_json'])
                configuration['reused_draft_from_run'] = reusable['id']
                configuration['provider_response'] = json.loads(reusable['configuration_json']).get('provider_response', {})
                stage('writing', 'Revalidating the saved draft against unchanged approved evidence')
            elif cover_letter_only:
                letter=writer.write_cover_letter(job,profile,analysis,selected)
                if any(fid not in {f.id for f in selected} for c in letter for fid in c.fact_ids):
                    raise ValueError('Cover letter cites unknown or unselected evidence.')
                draft=retained_draft.model_copy(update={'letter':letter})
            else:
                draft = writer.write(job, profile, analysis, selected)
            if not reusable:
                configuration["provider_response"] = getattr(writer, "metadata", {})
            self.db.save_stage(run_id, "configuration_json", configuration)
            self.db.save_stage(run_id, "draft_json", draft.model_dump())
            stage("validation", "Checking citations, ownership, metrics, technologies and structure")
            validation_facts = facts if cover_letter_only else selected
            report = validate_draft(draft, profile, validation_facts, job=job)
            failures = [item for item in report.issues if item.severity == 'HARD_FAIL']
            if (failures and hasattr(writer, 'revision_context') and not cover_letter_only
                    and all(item.rule != 'OWNERSHIP' for item in failures)):
                correction = {'initial_draft': draft.model_dump(), 'initial_report': report.model_dump()}
                configuration['automatic_correction'] = correction
                self.db.save_stage(run_id, 'configuration_json', configuration)
                self.db.save_stage(run_id, 'validation_json', report.model_dump())
                stage('validation', 'Requesting one correction for the failed claims before revalidation')
                from copy import copy
                repair_writer = copy(writer)
                repair_writer.revision_context = {
                    'previous_draft': draft.model_dump(), 'validation': {'issues': [item.model_dump() for item in failures]},
                    'instruction': 'Revise the failed claims using only selected evidence. Remove unsupported claims and retain unaffected text when possible.'}
                try:
                    draft = repair_writer.write(job, profile, analysis, selected)
                except ChatGPTUnavailable:
                    correction['failure_type'] = 'ChatGPTUnavailable'
                    raise
                except Exception as error:
                    correction['failure_type'] = type(error).__name__
                    if isinstance(error,ProviderError):
                        correction['failure_reason'] = str(error)
                        correction['provider_response'] = getattr(repair_writer,'metadata',{})
                else:
                    configuration['provider_response'] = getattr(repair_writer, 'metadata', {})
                    self.db.save_stage(run_id, 'draft_json', draft.model_dump())
                    stage('validation', 'Revalidating the corrected draft against the same evidence')
                    report = validate_draft(draft, profile, validation_facts, job=job)
                correction['result'] = report.outcome
            if report.outcome=='HARD_FAIL' and not cover_letter_only:
                candidate = omit_rejected_optional_claims(draft,report)
                if candidate is not None:
                    candidate_report = validate_draft(candidate,profile,validation_facts,job=job)
                    if candidate_report.outcome!='HARD_FAIL':
                        configuration['optional_claim_omission'] = {
                            'initial_draft':draft.model_dump(),'initial_report':report.model_dump()}
                        draft, report = candidate, candidate_report
                        self.db.save_stage(run_id,'draft_json',draft.model_dump())
                        stage('validation','Removed unsupported optional claims and revalidated the full package')
            configuration["factual_validation"] = report.model_dump()
            quality = review_writing(draft, job, analysis, brief=brief, profile=profile, facts=selected)
            configuration["writing_review"] = {"report": quality.model_dump(), "human_review_required": not profile.search_preferences.automatic_document_preparation,
                "scope": "Deterministic writing heuristics only; PASS is not proof of factual accuracy or persuasive quality."}
            self.db.save_stage(run_id, "configuration_json", configuration)
            self.db.save_stage(run_id, "validation_json", report.model_dump())
            if report.outcome == "HARD_FAIL":
                raise ValueError("Factual validation failed: " + "; ".join(i.rule for i in report.issues if i.severity == "HARD_FAIL"))
            stage("documents", "Creating the cover letter and retaining the validated resume" if cover_letter_only else "Creating Word documents")
            paths = create_documents(folder, profile, job, draft,
                template_path=self.workspace.path(template["relative_path"]) if "relative_path" in template else None,
                template_sha256=template.get("sha256"),
                **({'resume_source':self.workspace.path(retained_resume['relative_path']),'resume_sha256':retained_resume['sha256']} if cover_letter_only else {}))
            layout = {}
            if "relative_path" in template and settings.verify_rendered_layout:
                stage("layout_wait", "Waiting for the shared Word renderer; other preparation lanes may continue")
                with WORD_RENDER_LOCK:
                    stage("layout", "Verifying actual Word pagination and extracted text")
                    for kind, path in paths.items():
                        layout[kind] = verify_word_layout(path)
                configuration["layout_verification"] = layout
                self.db.save_stage(run_id, "configuration_json", configuration)
            issues = [*report.issues, *quality.issues]
            for kind, result in layout.items():
                if result.get("status") == "rendered":
                    if not result.get("text_matches") or not result.get("docx_unchanged"):
                        issues.append(Issue(severity="HARD_FAIL", rule="EXTRACTION", message=kind + ": rendered text or document integrity mismatch."))
                    if kind == "resume" and result["pages"] > draft.page_target:
                        issues.append(Issue(severity="REVIEW", rule="PAGINATION", message="Resume exceeds the intended page count; shorten relevant content without shrinking approved typography."))
                    if kind == "cover_letter" and result["pages"] > 1:
                        issues.append(Issue(severity="REVIEW", rule="PAGINATION", message="Cover letter exceeds one rendered page; revise content while preserving readable typography."))
            if any(i.severity == "HARD_FAIL" for i in issues):
                self.db.save_stage(run_id, "validation_json", Report(outcome="HARD_FAIL", issues=issues).model_dump())
                raise ValueError("Rendered document text or integrity validation failed.")
            verified = bool(layout) and all(r.get("status") == "rendered" for r in layout.values())
            issues.append(Issue(severity="REVIEW", rule="LAYOUT", message=(
                "Actual Word pagination and text extraction verified; visually inspect every page before approval."
                if verified else "Actual pagination is unverified; render and inspect every page before approval. Word count is not page verification.")))
            self.db.save_stage(run_id, "validation_json", Report(outcome="REVIEW", issues=issues).model_dump())
            overview = folder / "Application Overview.txt"
            qualification = (preparation_context or {}).get("qualification", {})
            text = [job.title + " at " + job.company, "Prepared for human review. No employer application was submitted.",
                    "Job URL: " + job.url, "Evidence revision: " + revision,
                    "Qualification: " + qualification.get("outcome", "Not assessed") + " (unchanged)",
                    "Validation: REVIEW", "", "Relevant supported accomplishments"]
            for item in [*draft.experience, *draft.projects]:
                text.append(getattr(item, "employer", None) or item.name)
                text.extend("- " + c.text + " [" + ", ".join(c.fact_ids) + "]" for c in item.bullets[:1])
            from collections import Counter
            counts = Counter(i.rule for i in issues)
            provider = getattr(writer, "metadata", {})
            provider_summary = {k: provider.get(k) for k in ("provider", "model", "reasoning_requested", "response_id")}
            provider_summary["tokens"] = {k: provider.get("usage", {}).get(k) for k in ("input_tokens", "output_tokens", "total_tokens")}
            text.extend(["", "Qualification and review considerations", *["- " + reason for reason in qualification.get("reasons", [])],
                         *["- " + reason for reason in qualification.get("unverified", [])],
                         "Unknown experience is not a confirmed skill gap.", "", "Validation findings",
                         *["- " + rule + ": " + str(count) + " finding(s)" for rule,count in counts.items()],
                         "Full findings remain in this run's validation record and the GUI View validation action.", "", "Live provider",
                         json.dumps(provider_summary, indent=2)])
            overview.write_text("\n".join(text), encoding="utf-8")
            paths["overview"] = overview
            documents = [(kind, str(path.relative_to(self.workspace.root)), digest(path.read_bytes())) for kind, path in paths.items()]
            self.db.complete(app_id, run_id, documents)
            cleared = self.apply_document_policy(app_id, applicant_id)
            stage("complete", "Validated documents cleared for employer preparation under the applicant's saved policy. No employer application was submitted."
                  if cleared else "Documents prepared; review the saved validation and preparation policy. No employer application was submitted.")
        except Exception as error:
            configuration.setdefault("provider_response", getattr(writer, "metadata", {}))
            try:
                self.db.save_stage(run_id, "configuration_json", configuration)
            except Exception:
                pass  # Preserve the original failure if the run/database is unavailable.
            # ProviderError messages are sanitized. Do not persist arbitrary transport envelopes.
            message = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__ + ": operation failed"
            self.db.fail(app_id, run_id, message[:2000], document_retry=bool(expected_failed_run))
            stage("failed", message[:2000])
            try:
                export_excel(self.workspace, self.db, applicant_id)
            except OSError:
                stage("export_warning", "Excel export unavailable; database retains the failure state.")
            raise
        finally:
            with self._lock:
                self._active.discard(app_id)
        try:
            export_excel(self.workspace, self.db, applicant_id)
        except OSError:
            stage("export_warning", "Excel export could not be saved. Close the workbook and export again; database and documents are preserved.")
        try:
            from .application_folders import sync_package
            sync_package(self,applicant_id,{'application_id':app_id})
        except (OSError,ValueError,KeyError,sqlite3.Error):
            stage('export_warning','Validated originals are safe; application folder synchronization needs review.')
        return self.db.application(app_id, applicant_id)

    def document_paths(self, app_id, applicant_id, *, readable=True, run_id=None):
        app = self.db.application(app_id, applicant_id)
        if run_id and run_id!=app['latest_run_id'] and self.db.run(run_id,applicant_id)['application_id']!=app_id:
            raise ValueError('Saved documents do not belong to this application.')
        run_id=run_id or app['latest_run_id']
        if not run_id:
            return {}
        result = {}
        for record in self.db.documents(run_id, applicant_id):
            path = self.workspace.path(record["relative_path"])
            if digest(path.read_bytes()) != record["sha256"]:
                raise ValueError("Generated document changed after validation. Prepare a new run before approval.")
            result[record["kind"]] = path
        if readable and result:
            from .documents import application_view
            return application_view(self.workspace,self.db.profile(applicant_id),app_id,run_id,
                                    app["company"],app["title"],result)
        return result

    def application_folder(self, app_id, applicant_id):
        from .application_folders import sync_package
        return sync_package(self,applicant_id,{'application_id':app_id})

    def prepare_employer(self, app_id, applicant_id, destination, *, basis, browser=None, read_only=False, manual_handoff=False,
                         allow_attachments=True, progress=lambda _:None):
        from .employer import EmployerPreparation
        with self._browser_preparation_lock:
            app=self.db.application(app_id,applicant_id)
            if app['latest_run_id']:
                run=self.db.run(app['latest_run_id'],applicant_id)
                context=json.loads(run['configuration_json']).get('preparation_context',{})
                if context.get('mode')=='manual_completion' and not (context.get('documents_first') and manual_handoff):
                    raise ValueError('Use the saved manual application link and documents.')
            if not getattr(self,'_employer',None):
                self._employer=EmployerPreparation(self,browser)
            elif browser is not None and self._employer.browser is None:
                self._employer.browser=browser
            row=self._employer.prepare(app_id,applicant_id,destination,basis=basis,read_only=read_only,
                                       manual_handoff=manual_handoff,allow_attachments=allow_attachments,progress=progress)
        return row if manual_handoff or json.loads(row['details_json']).get('defer_document_uploads') else self._automatic_email_check(applicant_id,row)

    def _automatic_email_check(self,applicant_id,row):
        controller=getattr(self,'_employer',None)
        details=json.loads(row['details_json'])
        if (details.get('read_only') or self.db.submission_attempt(row['application_id'],applicant_id)
            or not self.workspace.path('gmail',applicant_id,'credentials.dpapi').is_file()
            or not controller or not hasattr(controller.browser,'email_ownership_challenge')):return row
        try:
            if controller.browser.email_ownership_challenge(row['id']) and self.gmail_client(applicant_id).status()['connected']:
                self.verify_employer_email(applicant_id)
                return self.db.employer_session(row['id'],applicant_id)
        except Exception:
            result={'status':'NEEDS_ATTENTION','reason':'Email verification connection or contract needs review. No automatic retry.','submitted':False}
            details['email_verification']=result
            return self.db.update_employer_session(row['id'],applicant_id,'NEEDS_ATTENTION',result['reason'],details)
        return row

    def employer_status(self, applicant_id):
        return self.db.active_employer_session(applicant_id)

    def _human_handoff(self):
        from .handoff import HumanHandoff
        if not hasattr(self,'_handoff'):self._handoff=HumanHandoff(self)
        return self._handoff

    def handoff_queue(self,applicant_id):
        from .handoff import queue
        return queue(self,applicant_id)

    def application_statistics(self, applicant_id, *, clock=None):
        from .application_queue import application_statistics
        return application_statistics(self,applicant_id,clock=clock)

    def check_application_form(self, applicant_id, job_id, *, checker=None, refresh=False):
        from .application_queue import check_form
        with self._browser_preparation_lock:
            return check_form(self,applicant_id,job_id,checker=checker,refresh=refresh)

    def decorate_application_queue(self, applicant_id, rows):
        from .application_queue import decorate
        automatic=self.db.profile(applicant_id).search_preferences.automatic_document_preparation
        result=[]
        for row in decorate(self,applicant_id,rows):
            row=dict(row,automatic_document_preparation=automatic)
            if automatic:
                row['missing']=[('Document validation or quality needs attention; personal document approval is not required.'
                    if message=='Approved document review is required before employer preparation.' else message)
                    for message in row.get('missing',[])]
            result.append(row)
        return result

    def inspect_job_page(self, applicant_id, row, *, opener=None):
        from .application_queue import inspect_job_url
        return inspect_job_url(self,applicant_id,row,opener=opener)

    def queue_disposition(self, applicant_id, row, action, *, reason=''):
        from .application_queue import disposition
        return disposition(self,applicant_id,row,action,reason=reason)

    def review_human_handoff(self,applicant_id):return self._human_handoff().review(applicant_id)

    def arm_human_handoff(self,applicant_id,review_id,authorization,reviewer,*,progress=lambda _:None):
        return self._human_handoff().arm(applicant_id,review_id,authorization,reviewer,progress=progress)

    def observe_human_handoff(self,applicant_id):return self._human_handoff().observe(applicant_id)

    def continue_human_handoff(self,applicant_id):return self._human_handoff().continue_application(applicant_id)

    def begin_human_handoff(self,application_id,applicant_id,session_id,*,progress=lambda _:None,reveal=True):
        """Explicit queue Continue/double-click; manual-only authorization."""
        return self._human_handoff().begin(applicant_id,application_id,session_id,progress=progress,reveal=reveal)

    def gmail_client(self,applicant_id):
        self.db.profile(applicant_id)
        from .gmail import GmailClient
        if not hasattr(self,'_gmail_clients'):self._gmail_clients={}
        if applicant_id not in self._gmail_clients:
            self._gmail_clients[applicant_id]=GmailClient(self.workspace.path('gmail',applicant_id))
        return self._gmail_clients[applicant_id]

    def verify_employer_email(self,applicant_id,*,timeout=30):
        from .email_verification import EmailVerificationMonitor
        attention=lambda reason:{'status':'NEEDS_ATTENTION','reason':reason,'submitted':False}
        session,browser,details=self._supervised_submission()._owner(applicant_id)
        # Never touch the protected UNKNOWN row, search its mailbox, or enter a
        # code to reconcile an uncertain application outcome.
        if self.db.submission_attempt(session['application_id'],applicant_id):
            return attention('A submission attempt already exists. Reconcile employer acceptance before any automatic email action.')
        if details.get('read_only'):return attention('Read-only preparation cannot enter verification codes.')
        if not hasattr(browser,'email_ownership_challenge'):return attention('No reviewed ordinary email-ownership adapter.')
        challenge=browser.email_ownership_challenge(session['id'])
        if not challenge:return attention('No reviewed ordinary email-ownership adapter. Human/security challenges require manual attention.')
        if challenge.employer!=self.db.application(session['application_id'],applicant_id)['company'] or challenge.recipient.casefold()!=self.db.profile(applicant_id).email.casefold():
            return attention('Email challenge identity does not match the current application.')
        if not hasattr(self,'_email_monitors'):self._email_monitors={}
        monitor=self._email_monitors.setdefault(applicant_id,EmailVerificationMonitor(self.gmail_client(applicant_id)))
        result=monitor.run(challenge,browser,timeout=timeout)
        details['email_verification']=result
        self.db.update_employer_session(session['id'],applicant_id,'NEEDS_ATTENTION',result['reason'],details)
        return result

    def _supervised_submission(self):
        from .submission import SupervisedSubmission
        if not hasattr(self,'_submission_workflow'):self._submission_workflow=SupervisedSubmission(self)
        return self._submission_workflow

    def review_employer_submission(self,applicant_id):
        return self._supervised_submission().review(applicant_id)

    def submit_employer(self,applicant_id,review_id,authorization,reviewer):
        return self._supervised_submission().submit(applicant_id,review_id,authorization,reviewer)

    def reconcile_employer_submission(self,applicant_id):
        return self._supervised_submission().reconcile(applicant_id)

    def review_employer_verification(self,applicant_id):
        return self._supervised_submission().review_verification(applicant_id)

    def continue_employer_verification(self,applicant_id,review_id,authorization,reviewer):
        return self._supervised_submission().continue_verification(applicant_id,review_id,authorization,reviewer)

    def save_answer(self, applicant_id, answer, *, expected_revision=None):
        saved=self.db.save_answer(applicant_id,answer,expected_revision=expected_revision)
        path=self.workspace.path('answers',applicant_id+'.json');temporary=path.with_suffix('.'+uuid4().hex+'.tmp')
        try:
            temporary.write_text(json.dumps([entry.model_dump() for entry in self.db.answers(applicant_id)],indent=2),encoding='utf8')
            temporary.replace(path)
        finally:temporary.unlink(missing_ok=True)
        return saved

    def inspect_employer(self, applicant_id, *, explicit_answer_ids=()):
        from .employer import process_alive
        controller=getattr(self,'_employer',None)
        active=self.db.active_employer_session(applicant_id)
        if not active:raise ValueError('No active employer session for this applicant.')
        if not controller or controller.session_id!=active['id'] or not controller.browser:
            details = json.loads(active['details_json'])
            if process_alive(details['owner_pid']):
                raise ValueError('Inspect this session from its owning engine window; that process is still running.')
            if active['state'] == 'INTERRUPTED':
                return active
            return self.db.update_employer_session(active['id'],applicant_id,'INTERRUPTED',
                'Browser state cannot be recovered automatically. Close the old session, then start fresh.',details)
        row=controller.scan(applicant_id,explicit_answer_ids=explicit_answer_ids)
        return self._automatic_email_check(applicant_id,row)

    def show_employer_browser(self, applicant_id):
        if not hasattr(self,'_employer'):raise ValueError('No browser in this process. Inspect the saved session status.')
        self._employer.foreground(applicant_id)
        return self.db.employer_session(self._employer.session_id, applicant_id)

    def close_employer(self, applicant_id):
        from .employer import EmployerPreparation
        active=self.db.active_employer_session(applicant_id)
        if not active:raise ValueError('No active employer session.')
        controller = getattr(self, '_employer', None)
        if not controller or controller.session_id != active['id']:
            controller = EmployerPreparation(self)
            controller.session_id = active['id']
        return controller.close(applicant_id)

    def approve(self, app_id, applicant_id, reviewer):
        app = self.db.application(app_id, applicant_id)
        if not self.document_paths(app_id, applicant_id):
            raise ValueError("No complete documents to approve.")
        run = self.db.run(app["latest_run_id"], applicant_id)
        if json.loads(run["validation_json"])["outcome"] == "HARD_FAIL":
            raise ValueError("Factual validation must pass before review approval.")
        self.db.approve(app_id, applicant_id, reviewer, app["latest_run_id"])

    def apply_document_policy(self, app_id, applicant_id):
        """Clear validated documents for preparation, never for submission."""
        if not self.db.profile(applicant_id).search_preferences.automatic_document_preparation:
            return False
        app = self.db.application(app_id, applicant_id)
        if app['status'] != 'NEEDS_REVIEW' or self.db.submission_attempt(app_id, applicant_id):
            return False
        run = self.db.run(app['latest_run_id'], applicant_id)
        configuration = json.loads(run['configuration_json'])
        report = json.loads(run['validation_json'])
        layout = configuration.get('layout_verification', {})
        draft = Draft.model_validate_json(run['draft_json'])
        if (run['status'] != 'COMPLETE' or report['outcome'] == 'HARD_FAIL'
            or any(i['severity'] == 'HARD_FAIL' for i in report.get('issues', []))
            or any(configuration.get(name, {}).get('outcome') == 'HARD_FAIL'
                   for name in ('factual_validation',))
            or not all(layout.get(kind, {}).get('status') == 'rendered'
                       and layout[kind].get('text_matches') and layout[kind].get('docx_unchanged')
                       and 0 < layout[kind].get('pages', 0) <= limit
                       for kind, limit in [('resume', draft.page_target), ('cover_letter', 1)])):
            return False
        # Existing approval checks verify both applicant ownership and current
        # document hashes. The audit label records policy, not personal review.
        self.approve(app_id, applicant_id, 'Applicant-authorized automatic document preparation policy (2026-11-17)')
        policy = {
            'automatic': True, 'personal_review': False, 'uploads_permitted': True,
            'automatic_submission_authorized': False, 'validation_unchanged': True}
        self.db.event(app_id, run['id'], 'document_policy',
                      json.dumps(policy, sort_keys=True))
        return True

    def recover(self, app_id, applicant_id):
        with self._lock:
            if app_id in self._active:
                raise ValueError("This application is still running in this process.")
        self.db.recover(app_id, applicant_id)

    def set_search_preferences(self, applicant_id, preferences):
        preferences = SearchPreferences.model_validate(preferences)
        self.db.set_preferences(applicant_id, preferences)
        # Keep the human-editable import template consistent without touching
        # approved bank bytes, facts or historical profile snapshots.
        path = self.workspace.path("profiles", applicant_id + ".json")
        path.write_text(self.db.profile(applicant_id).model_dump_json(indent=2), encoding="utf-8")

    def start_discovery(self, applicant_id, *, source=None, posting_url=None, posting_details=None,
                        source_plan_from=None, retry_linkedin=False, linkedin_details=(), linkedin_only=False):
        from .job_search import manual_source, search_plan
        from .discovery import FetchResult
        from .job_intake import applicant_posting
        from .models import SourceSpec
        from .posting_resolution import LINKEDIN_RESOLUTION_LIMIT, retry_due, supplied_lead

        profile = self.db.profile(applicant_id)
        preferences=profile.search_preferences
        since = self.workspace.operational_since()
        job = None
        retry_spec = SourceSpec(source='manual', board='resolve-linkedin', company='Saved LinkedIn leads')
        retry_jobs = []
        if retry_linkedin:
            preferences = preferences.model_copy(update={'sources': [retry_spec]})
        elif posting_details is not None:
            job = applicant_posting({**posting_details, 'url': posting_url})
            preferences = preferences.model_copy(update={'sources': [SourceSpec(source='manual', board='import', company='Applicant import')]})
        elif posting_url is not None:
            preferences=preferences.model_copy(update={'sources':[manual_source(posting_url,preferences.sources)]})
        elif source_plan_from is not None:
            previous=self.db.discovery_batch(source_plan_from,applicant_id)
            if since and previous['created_at'] < since:
                raise ValueError('Historical searches are read-only. Start a new search in the active workspace.')
            saved=SearchPreferences.model_validate_json(previous['preferences_json'])
            preferences=preferences.model_copy(update={'sources':saved.sources})
        elif source is None or since:
            preferences=search_plan(preferences,operational=bool(since))
            if linkedin_only:
                alerts = [spec for spec in preferences.sources if spec.source=='job_alert' and spec.board=='linkedin']
                if not alerts:
                    raise ValueError('Enable LinkedIn job alerts in Settings before starting this search.')
                preferences = preferences.model_copy(update={'sources':alerts})
        automatic_retry = (source is None and not posting_url and source_plan_from is None and since
                           and any(spec.source == 'job_alert' and spec.board == 'linkedin' for spec in preferences.sources))
        if retry_linkedin or automatic_retry:
            max_retries = min(LINKEDIN_RESOLUTION_LIMIT, preferences.discovery_batch_limit if retry_linkedin
                              else max(1, preferences.discovery_batch_limit - len(preferences.sources)))
            previous = self.db.latest_discovery_batch(applicant_id, since=since) if automatic_retry else None
            if previous and not self.db.discovery_rows(previous['id'],applicant_id):
                with self.db.connect() as conn:
                    previous = conn.execute('''SELECT d.id FROM discovery_batches d WHERE d.applicant_id=? AND d.created_at>=?
                        AND EXISTS (SELECT 1 FROM batch_jobs b WHERE b.batch_id=d.id)
                        ORDER BY d.created_at DESC,d.rowid DESC LIMIT 1''',(applicant_id,since)).fetchone()
            pending = self.db.unresolved_linkedin_leads(applicant_id, since=since, limit=max_retries,
                carry_verified_from=previous['id'] if previous else '')
            if automatic_retry and preferences.discovery_batch_limit <= len(preferences.sources):
                current = datetime.now(timezone.utc)
                pending = [lead for lead in pending if lead.description_quality != 'full' and retry_due(lead, current)]
            by_id = {lead.provenance['linkedin_job_id']: lead for lead in pending}
            for data in linkedin_details:
                lead = supplied_lead(data)
                key = lead.provenance['linkedin_job_id']
                if saved := by_id.get(key):
                    provenance = {**saved.provenance, **lead.provenance}
                    new_evidence = any(provenance.get(name) != saved.provenance.get(name)
                                       for name in ('resolution_candidate', 'resolution_fingerprints', 'resolution_requisition'))
                    if new_evidence and saved.provenance.get('official_verification') != 'Rate limited':
                        provenance.pop('official_verification_retry_at', None)
                    lead = saved.model_copy(update={'provenance': provenance,
                        'employment_type': lead.employment_type if lead.employment_type != 'Unknown' else saved.employment_type})
                by_id[key] = lead
            retry_jobs = list(by_id.values())[:max_retries]
            if retry_linkedin and not retry_jobs:
                raise ValueError('No saved LinkedIn leads need posting resolution.')
            if automatic_retry and retry_jobs:
                preferences = preferences.model_copy(update={'sources': [retry_spec, *preferences.sources]})
        preferences.check_ready()
        revision, _ = load_facts(self.workspace, self.db, applicant_id)
        mode = "live" if source is None or source.is_live else "test"
        batch_id = self.db.create_discovery_batch(applicant_id, revision, profile, preferences, mode)
        if job is not None:
            result = FetchResult(jobs=[job],raw_count=1,endpoint='',status='applicant supplied')
            self.db.save_discovery_fetch(batch_id,'manual:import',result.model_dump_json())
        if retry_jobs:
            result = FetchResult(jobs=retry_jobs, raw_count=len(retry_jobs), endpoint='', status='saved LinkedIn leads')
            self.db.save_discovery_fetch(batch_id, retry_spec.cache_key, result.model_dump_json())
        return batch_id

    def set_education(self, applicant_id, education):
        """Explicit human-approved metadata only; never called by providers."""
        self.db.set_education(applicant_id, education)
        path = self.workspace.path("profiles", applicant_id + ".json")
        path.write_text(self.db.profile(applicant_id).model_dump_json(indent=2), encoding="utf-8")

    def set_github(self, applicant_id, github):
        self.db.set_github(applicant_id,github)
        self.workspace.path("profiles",applicant_id+".json").write_text(
            self.db.profile(applicant_id).model_dump_json(indent=2),encoding="utf-8")

    def set_writing_voice(self, applicant_id, voice):
        """Explicit applicant-approved style settings; never imports evidence."""
        self.db.set_writing_voice(applicant_id, voice)
        self.workspace.path("profiles", applicant_id + ".json").write_text(
            self.db.profile(applicant_id).model_dump_json(indent=2), encoding="utf-8")

    def discovery_is_active(self, batch_id):
        with self._lock:
            return batch_id in self._discovery_active

    def run_discovery(self, batch_id, applicant_id, *, source=None, progress=lambda _: None,
                      check_forms=False, form_checker=None, writer=None, source_positions=None,documents_first=False,preparation_limit=None,
                      suspend=lambda:False):
        from .discovery_pipeline import run
        return run(self,batch_id,applicant_id,source=source,progress=progress,
                   check_forms=check_forms,form_checker=form_checker,writer=writer,source_positions=source_positions,
                   documents_first=documents_first,preparation_limit=preparation_limit,suspend=suspend)

    def control_discovery(self, batch_id, applicant_id, action):
        if action == 'resume' and self.db.discovery_batch(batch_id,applicant_id)['created_at'] < self.workspace.operational_since():
            raise ValueError('Historical searches cannot be resumed.')
        self.db.control_discovery(batch_id, applicant_id, action)

    def reconcile_discovery(self, applicant_id):
        """Reassess stored observations in a new, explicitly cached/test batch.

        Old assessments and source snapshots remain historical evidence. No HTTP,
        model, document generation or application mutations are performed.
        """
        if self.workspace.operational_since():
            raise ValueError('Archived search batches are available in History. Start an approved active search to find new work.')
        with self.db.connect() as conn:
            rows = list(conn.execute("""SELECT o.payload_json FROM batch_jobs b
                JOIN discovery_batches d ON d.id=b.batch_id
                JOIN job_observations o ON o.id=b.observation_id
                WHERE d.applicant_id=? ORDER BY d.created_at DESC, o.observed_at DESC""", (applicant_id,)))
        jobs, seen = [], set()
        for row in rows:
            job = DiscoveredJob.model_validate_json(row[0])
            from .discovery import identity_key
            key = identity_key(job.source, job.board, job.job_url, job.requisition_id)
            if key not in seen:
                jobs.append(job)
                seen.add(key)
        class CachedSource:
            is_live = False
            def fetch(self, spec):
                subset = [job for job in jobs if job.source == spec.source and job.board == spec.board]
                return FetchResult(jobs=subset, raw_count=len(subset), endpoint="cached-reconciliation:no-live-verification")
        source = CachedSource()
        batch_id = self.start_discovery(applicant_id, source=source)
        # Include prior off-direction jobs so the correction remains reviewable.
        profile = self.db.profile(applicant_id)
        _, facts = load_facts(self.workspace, self.db, applicant_id)
        for job in jobs:
            job_id, _ = self.db.ingest_discovered(batch_id, applicant_id, job)
            self.db.save_qualification(batch_id, job_id, evaluate(job, profile, facts, profile.search_preferences,
                eligibility_answers=self.db.answers(applicant_id)))
        self.run_discovery(batch_id, applicant_id, source=source)
        with self.db.connect() as conn:
            previous = [dict(r) for r in conn.execute("""SELECT b.* FROM batch_jobs b
                JOIN discovery_batches d ON d.id=b.batch_id
                WHERE d.applicant_id=? AND b.selected=1 AND b.batch_id<>?""", (applicant_id, batch_id))]
        audit = self.workspace.path('audit', 'reconciliation-' + batch_id + '.json')
        audit.parent.mkdir(exist_ok=True)
        with audit.open('x', encoding='utf-8') as stream:
            json.dump(dict(applicant_id=applicant_id, replacement_batch=batch_id,
                           previous_selected=previous, source='Stored observations; not a fresh live fetch'), stream, indent=2)
        self.db.retire_previous_selections(applicant_id, batch_id)
        return batch_id

    def retry_failed_preparation(self, applicant_id, app_id, failed_run_id, *, progress=lambda _: None, **kwargs):
        app = self.db.application(app_id, applicant_id)
        if app['status'] != 'FAILED' or app['latest_run_id'] != failed_run_id:
            raise ValueError('Select the latest failed document preparation run.')
        run = self.db.run(failed_run_id, applicant_id)
        config = json.loads(run['configuration_json'])
        batch_id = config.get('preparation_context', {}).get('discovery_batch_id')
        row = self.db.discovery_row(batch_id, applicant_id, app['job_id']) if batch_id else None
        if (run['status'] != 'FAILED' or not row or not row['selected'] or row['queue_status'] != 'FAILED'
                or row['queue_batch_id'] != batch_id or row['queue_observation_id'] != row['observation_id']
                or config.get('source_observation_id') != row['observation_id']):
            raise ValueError('The failed run no longer matches the exact saved queue observation.')
        if self.db.active_employer_session(applicant_id):
            raise ValueError('Finish the existing employer session before retrying document preparation.')
        kwargs.setdefault('documents_first', bool(config.get('preparation_context', {}).get('documents_first')))
        return self.prepare_discovered(batch_id, applicant_id, app['job_id'], progress=progress,
                                       expected_failed_run=failed_run_id, **kwargs)

    def recover_interrupted_documents(self, applicant_id):
        """Recover only document workers that Windows proves are no longer running."""
        from .browser_recovery import windows_process_info
        from .existing_window import windows_processes
        from .application_queue import duplicate_reason

        processes = windows_processes() if os.name == 'nt' else None
        if not processes:
            return
        with self.db.connect() as conn:
            rows = conn.execute('''SELECT a.id,a.job_id,a.latest_run_id,r.configuration_json FROM applications a
                JOIN runs r ON r.id=a.latest_run_id AND r.application_id=a.id
                WHERE a.applicant_id=? AND a.created_at>=? AND a.status='PREPARING' AND r.status='RUNNING'
                AND json_extract(r.configuration_json,'$.preparation_context.documents_first')=1''',
                (applicant_id,self.workspace.operational_since())).fetchall()
        for row in rows:
            configuration = json.loads(row['configuration_json'])
            worker = configuration.get('document_worker', {})
            pid, original = worker.get('pid'), worker.get('creation')
            if not isinstance(pid,int) or pid <= 0 or duplicate_reason(self,applicant_id,row['job_id']):
                continue
            if pid in processes:
                current = windows_process_info(pid)[0]
                if not original or not current or current == original:
                    continue
            reason = 'Interrupted document worker stopped. Saved for the next preparation run.'
            self.db.fail(row['id'],row['latest_run_id'],reason)
            if previous_run := configuration.get('preparation_context',{}).get('upgrade_from'):
                self.db.preserve_prior_ready_run(row['id'],applicant_id,previous_run)
                continue
            self.db.update_queue_preparation(applicant_id,row['job_id'],'FAILED',reason,row['id'])
            self.db.save_queue_note(applicant_id,'job:'+row['job_id'],job_id=row['job_id'],details={
                'document_retry_run':row['latest_run_id'],'stage':'deferred','reason':reason,'issue_category':'System Issue'})

    def tailoring_upgrade(self, applicant_id, app_id):
        from .application_queue import duplicate_reason, note_for, rejected_opportunity
        from .manual_opportunity import official_review_destination
        from .posting_review import PostingReviews, posting_hold
        from .qualification import document_preparation_hold

        app = self.db.application(app_id,applicant_id)
        if (app['status']!='READY' or app['created_at'] < self.workspace.operational_since()
                or duplicate_reason(self,applicant_id,app['job_id'])):
            return None
        note = note_for(self,applicant_id,app['job_id'])
        if note and (note['archived'] or rejected_opportunity(json.loads(note['details_json']))):
            return None
        run = self.db.run(app['latest_run_id'],applicant_id)
        if json.loads(run['configuration_json']).get('preparation_context',{}).get('tailoring')!='role-targeted':
            return None
        with self.db.connect() as conn:
            newest = conn.execute('''SELECT b.observation_id,b.batch_id,b.job_id,o.payload_json
                FROM batch_jobs b JOIN discovery_batches d ON d.id=b.batch_id
                JOIN job_observations o ON o.id=b.observation_id
                WHERE d.applicant_id=? AND b.job_id=? AND d.created_at>=?
                ORDER BY d.created_at DESC,d.rowid DESC LIMIT 1''',
                (applicant_id,app['job_id'],self.workspace.operational_since())).fetchone()
        if not newest:
            return None
        job = DiscoveredJob.model_validate_json(newest['payload_json'])
        profile = self.db.profile(applicant_id)
        review = PostingReviews(self.db,self.workspace,applicant_id).review(dict(newest),job)
        if (job.description_quality!='full' or not official_review_destination(job) or posting_hold(job,review)
                or document_preparation_hold(job,None,profile.search_preferences)):
            return None
        return run['id'], dict(newest), job

    def improve_tailoring(self, applicant_id, app_id, previous_run, *, progress=lambda _:None, **kwargs):
        upgrade = self.tailoring_upgrade(applicant_id,app_id)
        if not upgrade or upgrade[0]!=previous_run or self.db.active_employer_session(applicant_id):
            raise ValueError('An exact full posting and an idle employer worker are required to improve tailoring.')
        _, source, job = upgrade
        profile = self.db.profile(applicant_id); _, facts = load_facts(self.workspace,self.db,applicant_id)
        current = evaluate(job,profile,facts,profile.search_preferences,eligibility_answers=self.db.answers(applicant_id))
        try:
            result = self.prepare(applicant_id,JobInput(company=job.company,title=job.title,description=job.description,url=job.apply_url),
                discovered_job_id=source['job_id'],observation_id=source['observation_id'],progress=progress,retry=True,
                expected_ready_run=previous_run,preparation_context={'mode':'automatic_preparation','documents_first':True,
                'tailoring':'full-posting','upgrade_from':previous_run,'discovery_batch_id':source['batch_id'],
                'qualification':current.model_dump()},**kwargs)
        finally:
            self.db.preserve_prior_ready_run(app_id,applicant_id,previous_run)
        if result['status']=='READY':
            self.db.save_queue_note(applicant_id,'job:'+source['job_id'],job_id=source['job_id'],details={
                'manual_only':False,'manual_documents':False,'manual_destination':None,'stage':'documents','reason':''})
        return result['status']=='READY'

    def prepare_discovered(self, batch_id, applicant_id, job_id, *, review_only=False, progress=lambda _: None,
                           verified_form=None, expected_failed_run=None, documents_first=False, **kwargs):
        from .application_queue import duplicate_reason, note_for, prepared_linkedin_jobs, rejected_opportunity
        from .manual_opportunity import document_fallback, himalayas_link, manual_destination, preparation_destination
        from .posting_review import PostingReviews, posting_hold, reviewed_manual_job
        from .qualification import document_preparation_hold, preparation_hold_reason

        batch = self.db.discovery_batch(batch_id, applicant_id)
        if batch['created_at'] < self.workspace.operational_since():
            raise ValueError('Historical preparation is parked. Restore a validated package or use Add Job to reconsider an exact posting.')
        row = self.db.discovery_row(batch_id, applicant_id, job_id)
        if not row or (not row["selected"] and not review_only):
            raise ValueError("Select a qualified job from the processing queue.")
        if row['qualification_revision_id'] != self.db.active_evidence(applicant_id)['id']:
            raise ValueError('Career evidence has a newer approved revision. Refresh saved qualifications before preparation.')
        if review_only and self.workspace.environment != "dev":
            raise ValueError("Supervised review preparation is restricted to development.")
        job = DiscoveredJob.model_validate_json(row["payload_json"])
        note = note_for(self, applicant_id, job_id)
        if note and (note['archived'] or rejected_opportunity(json.loads(note['details_json']))):
            raise ValueError('The applicant deliberately rejected this posting.')
        if duplicate_reason(self, applicant_id, job_id):
            raise ValueError('A prior submission exists for this requisition. Reconciliation only.')
        if (documents_first and (listing := job.provenance.get('linkedin_job_id'))
                and prepared_linkedin_jobs(self.db,applicant_id).get(listing,set()) - {job_id}):
            raise ValueError('A validated package already exists for this LinkedIn listing.')
        review = PostingReviews(self.db, self.workspace, applicant_id).review(row, job)
        if hold := posting_hold(job, review):
            raise ValueError(hold)
        job = reviewed_manual_job(job, review)
        # Recheck current policy and the clock at handoff, including historical
        # batches made before these gates existed. Old selected flags grant no bypass.
        profile = self.db.profile(applicant_id)
        _, facts = load_facts(self.workspace, self.db, applicant_id)
        current = evaluate(job, profile, facts, profile.search_preferences,eligibility_answers=self.db.answers(applicant_id))
        destination=manual_destination(job)
        if documents_first and (route := preparation_destination(job)) and not route['verified']:
            destination = route
        if himalayas_link(job) and not destination:
            raise ValueError('The saved Himalayas application route needs verification before preparation.')
        hold_reason = document_preparation_hold if documents_first else preparation_hold_reason
        if hold := hold_reason(job,current,profile.search_preferences):
            raise ValueError(hold)
        if expected_failed_run and not documents_first and not destination:
            from .manual_opportunity import official_review_destination
            destination = official_review_destination(job)
            if not destination:
                raise ValueError('Verify the official posting before retrying documents.')
        if not documents_first and (batch['mode']=='live' or (verified_form is not None and not verified_form.get('usable'))) and not destination:
            if verified_form is None:
                feasibility=self.check_application_form(applicant_id,job_id)
            else:
                # A serial preflight may precede parallel document writing.
                # Reuse only the exact current saved check, never a caller's
                # unsupported PASS or another employer's form evidence.
                from datetime import datetime,timezone,timedelta
                note=note_for(self,applicant_id,job_id)
                saved=json.loads(note['details_json']).get('form_check') if note else None
                if (not saved or saved!=verified_form or (not saved.get('usable') and not document_fallback(job,saved))
                    or saved.get('official_url')!=job.job_url or saved.get('application_url')!=job.apply_url
                    or datetime.fromisoformat(saved['checked_at'])<datetime.now(timezone.utc)-timedelta(hours=1)):
                    raise ValueError('A current identity-bound serial form check is required before parallel documents.')
                feasibility=saved
            if not feasibility.get('usable'):
                destination=document_fallback(job,feasibility)
                if not destination:
                    raise ValueError('Needs Attention: '+feasibility['reason']+' No documents generated.')
                if preparation_hold_reason(job,current,profile.search_preferences):
                    raise ValueError('The opportunity is not eligible for documents-only preparation.')
        if not self.workspace.settings().preparation_enabled and "writer" not in kwargs:
            raise ValueError("Preparation gated: verify provider, applicant metadata and approved resume template first. No synthetic fallback will be used.")
        if review_only:
            if current.outcome=='Rejected' or current.career_status != "Eligible" or current.geography_status != "Eligible":
                raise ValueError("Review preparation requires an engineering-relevant job, eligible geography and compliance with the applicant's employment-type policy.")
            # Explicit document review is not qualification or automatic admission.
            # Keep source snapshots, decisions, selected flags and queue untouched.
            return self.prepare(applicant_id, JobInput(company=job.company, title=job.title,
                description=job.description, url=destination['url'] if destination else job.apply_url), discovered_job_id=job_id,
                observation_id=row["observation_id"], progress=progress,
                preparation_context={"mode": "review_only", "discovery_batch_id": batch_id,
                                     "qualification": current.model_dump()}, **kwargs)
        if not documents_first and not automatically_eligible(current, profile.search_preferences.stale_days):
            raise ValueError("Requalify this job: current engineering, location, freshness or evidence gates do not permit automatic preparation.")
        limited = job.description_quality != 'full'
        description = job.description
        if limited:
            description = 'Role-targeted preparation. Full posting details are unavailable. Use the known employer, role and any quoted listing details below.\n\n' + job.description
        if not expected_failed_run:
            self.db.update_queue_preparation(applicant_id, job_id, "PREPARING", "Preparing stored job details")
        try:
            result = self.prepare(applicant_id, JobInput(company=job.company, title=job.title,
                description=description, url=destination['url'] if destination else job.apply_url), discovered_job_id=job_id,
                observation_id=row["observation_id"], progress=progress,
                preparation_context={"mode":"manual_completion" if destination else "automatic_preparation","discovery_batch_id":batch_id,
                    "qualification":current.model_dump(),"documents_first":documents_first,
                    "tailoring":"role-targeted" if limited else "full-posting"}, retry=bool(expected_failed_run),
                expected_failed_run=expected_failed_run, **kwargs)
            if result["status"] in {"NEEDS_REVIEW", "READY"}:
                state, reason = "PREPARED", "Documents prepared; no employer submission"
                if destination:
                    details={'manual_destination':destination,'manual_only':True,'manual_documents':True}
                    if expected_failed_run:
                        details.update(stage='documents',reason='',failure_code=None,error_type=None,retryable=False,issue_category='')
                    self.db.save_queue_note(applicant_id,'job:'+job_id,job_id=job_id,details=details)
                if expected_failed_run and documents_first:
                    self.db.save_queue_note(applicant_id,'job:'+job_id,job_id=job_id,details={
                        'document_retry_run':None,'stage':'documents','reason':'','issue_category':''})
            elif result["status"] == "FAILED":
                state, reason = "FAILED", "Existing failed application requires an explicit retry"
            else:
                state, reason = "PREPARING", "Existing application is not yet prepared"
            self.db.update_queue_preparation(applicant_id, job_id, state, reason, result["id"])
            return result
        except ChatGPTUnavailable:
            if documents_first:
                with self.db.connect() as conn:
                    failed = conn.execute('''SELECT id,latest_run_id FROM applications
                        WHERE applicant_id=? AND job_id=? AND status='FAILED' ''',(applicant_id,job_id)).fetchone()
                if failed:
                    self.db.update_queue_preparation(applicant_id,job_id,'FAILED','ChatGPT unavailable; saved for the next preparation run',failed['id'])
                    self.db.save_queue_note(applicant_id,'job:'+job_id,job_id=job_id,details={
                        'document_retry_run':failed['latest_run_id'],'stage':'deferred','issue_category':'System Issue',
                        'reason':'ChatGPT unavailable. Documents can resume on the next preparation run.'})
            elif not expected_failed_run:
                self.db.update_queue_preparation(applicant_id,job_id,'FAILED','Preparation failed; see application history')
            raise
        except Exception:
            if not expected_failed_run:
                self.db.update_queue_preparation(applicant_id, job_id, "FAILED", "Preparation failed; see application history")
            raise
