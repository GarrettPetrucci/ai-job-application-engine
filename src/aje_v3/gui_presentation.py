"""Plain-language UI projection. Never changes ledger states or permissions."""

def submission_statistics_text(statistics):
    """Presentation only: totals come from the confirmed-submission ledger."""
    totals='Today: {today}   ·   Last 7 days: {last_7_days}   ·   All time: {all_time}'.format(**statistics)
    categories=statistics['by_category']
    groups='   ·   '.join(name+': '+str(categories.get(name,0)) for name in ('Strong Match','Growth Opportunity','Reach','Super Reach'))
    if statistics.get('unclassified'):groups+='   ·   Unclassified: '+str(statistics['unclassified'])
    return totals,groups

STATUS_LABELS={
 'PARTIALLY_PREPARED_FOR_REVIEW':'Ready for Review',
 'Ranked':'Ranked','Deferred':'Deferred','Skipped':'Skipped','Discovered':'Discovered',
 'Ready for Human Action':'Ready for You','Human Action in Progress':'In Progress',
 'Awaiting Verification':'Needs Attention','Submitted — Confirmed':'Applied',
 'UNKNOWN':'Submission Uncertain','Session Expired':'Session Closed',
 'Preparing':'Preparing','Needs Attention':'Needs Attention',
 'Qualified':'Ranked','Manual Completion':'Manual Completion',
 'Pending Form Preparation':'Pending Form Preparation','Unsupported Automation':'Unsupported Automation',
 'Blocked — Access':'Blocked — Access',
 'Confirmation pending':'Confirmation pending',
}


def present_application(row):
    value=dict(row);state=row['status'];label=STATUS_LABELS.get(state,'Needs Attention')
    action='Review Issue';kind='issue'
    if state in {'Ready for Human Action','Human Action in Progress','Awaiting Verification','PARTIALLY_PREPARED_FOR_REVIEW'}:
        if row.get('session_available'):
            action='Continue Application';kind='continue'
            if state=='Human Action in Progress' and row.get('handoff_released') and not row.get('has_submission_attempt'):
                label='Ready for Review' if row.get('preparation_status')=='PARTIALLY_PREPARED_FOR_REVIEW' else 'Ready for You'
        else:label='Session Closed';action='Reprepare Application' if row.get('can_reprepare') else 'Review Issue';kind='reprepare' if row.get('can_reprepare') else 'issue'
    elif state=='Submitted — Confirmed':
        if row.get('receipt'):
            action='View Confirmation';kind='confirmation'
        else:label='Submission Uncertain';action='View Status';kind='uncertain'
    elif state=='UNKNOWN':action='View Status';kind='uncertain'
    elif state=='Manual Completion':
        action='Open Application Link';kind='manual'
    elif state=='Session Expired' and row.get('can_reprepare'):action='Reprepare Application';kind='reprepare'
    elif state=='Preparing':
        if row.get('session_available') or row.get('preparation_active'):action='View Progress';kind='progress'
        else:label='Needs Attention'
    elif row.get('candidate'):action='Review Job';kind='job'
    elif row.get('app_status')=='NEEDS_REVIEW' and state!='Deferred':action='Approve Documents';kind='documents'
    elif row.get('can_reprepare'):action='Prepare Application';kind='reprepare'
    if row.get('app_status')=='NEEDS_REVIEW' and state not in {'UNKNOWN','Submitted — Confirmed','Deferred','Manual Completion'}:
        label='Needs Attention';action='Approve Documents';kind='documents'
        if row.get('automatic_document_preparation'):
            action='Review Validation';kind='issue'
    if label=='Ready for You' and row.get('missing'):
        label='Needs Attention';action='Review Issue';kind='issue'
    if row.get('website_issue') and state not in {'UNKNOWN','Submitted — Confirmed'}:
        label='Needs Attention';action='Inspect Job Page';kind='inspect'
    if row.get('history_database') or row.get('archived') and not row.get('receipt') and not row.get('archive_reason'):
        action='Inspect Job Page';kind='inspect'
    notes={
     'continue':'Choose Continue Application and wait for “You control Chrome” before using the employer’s Submit button.',
     'reprepare':'Your documents and answers are saved. The browser form has closed and must be prepared again.',
     'confirmation':'The employer confirmed receipt. Your submission and documents are saved.',
     'uncertain':'Receipt has not been established. This application cannot be retried until its outcome is reconciled.',
     'progress':'Your application is being prepared. You can keep using the app while it works.',
     'issue':'Review the information below before continuing. Your saved application will stay unchanged.',
     'job':'Review the match and requirements before creating application documents.',
     'manual':'Use the saved application link to review and complete the application yourself.',
     'documents':'Open and personally review your resume and cover letter below. Approve them only when their facts and layout are correct.',
     'inspect':'Open the saved official posting in your normal browser. This is not a preserved completed form and does not resume or submit it.',
    }
    value.update(display_status=label,action=action,action_kind=kind,next_copy=notes[kind])
    if state=='Manual Completion' and row.get('app_status')=='NEEDS_REVIEW':
        value['next_copy']='Review the saved document validation before using the documents to complete the application yourself.'
    if row.get('preparation_status',state)=='PARTIALLY_PREPARED_FOR_REVIEW' and kind=='continue':
        value['next_copy']='Your form is partially prepared. Choose Continue Application and wait for “You control Chrome,” then finish the checklist in the same form.'
    if state=='Session Expired':
        value['next_copy']='Your documents and completion history are saved. Use the owning GUI if it is still running; otherwise controlled form recovery is required. Previous entries and uploads are not assumed to survive.'
    if row.get('archive_reason'):value['next_copy']=row['archive_reason']+' '+notes['uncertain']
    if row.get('deferred_reason'):value['next_copy']=row['deferred_reason']
    if state=='Confirmation pending':
        next_copy = ('Review the email match against the original receipt.' if row.get('queue_note',{}).get('confirmation_review') else
                     'The applicant reported submission. Check email or record verified employer confirmation.')
        value.update(next_copy=next_copy,
                     can_record_confirmation=True,action='View Status',action_kind='uncertain')
    if kind=='uncertain' and row.get('has_submission_attempt') and not row.get('history_database'):
        value['next_copy']='If you saw the employer confirm receipt after you submitted, choose Record Employer Confirmation. Leave this application as uncertain until its receipt is established.'
        value['can_record_confirmation']=state=='UNKNOWN'
    if not row.get('archived') and label in {'Ready for Review','Ready for You','Needs Attention','In Progress'}:
        value['current_issues']=row.get('missing',[])
    else:
        value['current_issues']=[]
    if state=='Confirmation pending' and row.get('queue_note',{}).get('confirmation_review'):
        value['current_issues']=['An email could not be tied to this exact role. Review the employer evidence.']
    if (row.get('archived') and row.get('queue_note',{}).get('not_pursuing')
        and state not in {'UNKNOWN','Submitted — Confirmed'} and not row.get('has_submission_attempt','')):
        value.update(display_status='Not Pursuing',action='Reconsider',action_kind='reconsider',
                     next_copy='The application is archived. Reconsider to return it to review.',
                     pursuit_reason=row['queue_note']['pursuit_decisions'][-1]['reason'])
    return value


def application_matches(row,category):
    label=row['display_status']
    if category=='Archived':return bool(row.get('archived'))
    if row.get('archived'):return False
    if category=='All':return True
    if category=='In Progress':return label in {'Preparing','In Progress','Finding Jobs','Pending Form Preparation'}
    if category=='Needs Attention':
        return (label in {'Needs Attention','Session Closed','Submission Uncertain'} or
                label=='Confirmation pending' and bool(row.get('queue_note',{}).get('confirmation_review')))
    if category=='Ready for You':return label in {'Ready for You','Ready for Review'}
    return label==category


def dashboard_counts(rows,*,discovery_active=False,preparation_active=False):
    counts={name:sum(application_matches(row,name) for row in rows)
            for name in ('In Progress','Ready for You','Applied','Needs Attention')}
    # Discovery is one running operation, not one task per discovered posting.
    # Count a writer before its application row exists, without counting it twice.
    if preparation_active and not any(row.get('preparation_active') for row in rows):counts['In Progress']+=1
    if discovery_active:counts['In Progress']+=1
    return counts


def search_presentation(batch_status,*,active=False,working=False):
    if batch_status=='PAUSED':return ('Search paused','Resume Searching','Your progress is saved. Resume whenever you are ready.','resume')
    if batch_status=='STOPPING':return ('Finishing current search','Stopping…','The current request will finish safely.','stopping')
    if active and batch_status=='RUNNING':return ('Searching for jobs','Pause Searching','We are finding roles and checking how they match your profile.','pause')
    if batch_status=='RUNNING':return ('Search paused','Resume Searching','Resume your saved search without losing progress.','resume')
    if working:return ('Preparing applications','Start Searching','We are finishing the current application. Your progress is saved.','working')
    return ('Search is off','Start Searching','Find jobs that fit your profile. You always make the final submission.','start')


def match_summary(qualification):
    if not qualification:return 'Uses your saved profile and reviewed application documents.'
    skills=list(dict.fromkeys(qualification.get('matched_skills',[])))
    for requirement in qualification.get('requirements',[]):
        for skill in requirement.get('matched',[]):
            if skill not in skills:skills.append(skill)
    summary=('Matches your verified experience with '+', '.join(skills[:4])+'.' if skills else
        'Review this role against your experience before preparing documents.')
    confirmed=list(dict.fromkeys(qualification.get('confirmed_gaps',[])))
    undocumented=list(dict.fromkeys(skill for skill in qualification.get('unknown_skills',[])+qualification.get('missing_skills',[])
        if skill not in confirmed))
    if confirmed:summary+=' Confirmed gaps: '+', '.join(confirmed[:6])+'.'
    if undocumented:summary+=' Not documented: '+', '.join(undocumented[:8])+'.'
    context_prefixes=('role-specific years requirement is not independently established:',
        'general analytics tenure is shorter than the posting requests;',
        'only personal-project evidence supports a professional/production requirement:',
        'some requested skills have only in-progress evidence:',
        'some support is from personal projects, not professional employment.')
    context=[reason for reason in qualification.get('reasons',[]) if reason.casefold().startswith(context_prefixes)]
    review=list(dict.fromkeys(context+qualification.get('unverified',[])))
    if review:summary+=' Gaps to review: '+'; '.join(review[:3])[:500].rstrip('.')+'.'
    return summary
