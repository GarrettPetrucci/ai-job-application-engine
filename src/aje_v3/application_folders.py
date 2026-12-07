"""Copy-only, validated application packages. Canonical files/DB references never move."""
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock
from uuid import uuid4
from .documents import filename_component, windows_units

LOCK=RLock()
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def component(text,limit):
    value=filename_component(str(text),10000)
    if windows_units(value)>limit:
        suffix='-'+hashlib.sha256(str(text).encode()).hexdigest()[:8]
        value=value.encode('utf-16-le')[:(limit-len(suffix))*2].decode('utf-16-le',errors='ignore').rstrip(' .')+suffix
    return value

def safe(path,root):
    path=path.absolute();root=root.absolute()
    if not path.is_relative_to(root):raise ValueError('Application folder escapes the project.')
    current=path
    while current!=root:
        if current.is_symlink() or (current.exists() and current.resolve()!=current):raise ValueError('Application folders/files must not be links or junctions.')
        current=current.parent
    if root.resolve()!=root:raise ValueError('Application root must not be a link or junction.')
    return path

def atomic(path,data,root):
    safe(path,root)
    if path.exists() and path.read_bytes()==data:return
    temp=path.with_name('.'+uuid4().hex+'.tmp')
    try:temp.write_bytes(data);os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)

@contextmanager
def publication(root):
    with LOCK:
        safe(root,root.parent);root.mkdir(exist_ok=True)
        with safe(root/'.publication.lock',root).open('a+b') as handle:
            handle.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(handle.fileno(),msvcrt.LK_LOCK,1)
            else:
                import fcntl
                fcntl.flock(handle,fcntl.LOCK_EX)
            try:yield
            finally:
                handle.seek(0)
                if os.name=='nt':msvcrt.locking(handle.fileno(),msvcrt.LK_UNLCK,1)
                else:fcntl.flock(handle,fcntl.LOCK_UN)

def filename(folder,company,title,kind,run_id,suffix):
    prefix='Resume_' if kind=='resume' else 'Cover_Letter_'
    stem=re.sub(r'\s+','_',filename_component(company+'_'+title,10000))
    budget=240-windows_units(str(folder/'.versions'/run_id))-1
    name=prefix+stem+suffix
    if windows_units(prefix+stem+'.docx')>budget:
        digest='-'+hashlib.sha256((company+'\0'+title).encode()).hexdigest()[:8]
        size=budget-len(prefix+digest+'.docx')
        if size<8:raise ValueError('Project path is too long for a safe Windows application package.')
        name=prefix+stem.encode('utf-16-le')[:size*2].decode('utf-16-le',errors='ignore').rstrip(' ._')+digest+suffix
    return name

def _source(engine,owner,row):
    if row.get('history_database'):
        from .application_queue import history_rows
        known=next((r for r in history_rows(engine,owner) if r['application_id']==row['application_id']),None)
        if not known:raise ValueError('Historical package ownership is not verified.')
        db=Path(known['history_database']).resolve();app_id=known['history_application']
    else:db=engine.workspace.database;app_id=row['application_id']
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as c:
        c.row_factory=sqlite3.Row
        app=c.execute('SELECT a.*,j.company,j.title,j.url FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.applicant_id=?',(app_id,owner)).fetchone()
        if not app:raise ValueError('Application ownership mismatch.')
        confirmed=c.execute('SELECT * FROM confirmed_submissions WHERE application_id=?',(app_id,)).fetchone()
        attempt=c.execute('SELECT * FROM supervised_submission_attempts WHERE application_id=? AND applicant_id=?',(app_id,owner)).fetchone()
        run_id=confirmed['document_run_id'] if confirmed else attempt['document_run_id'] if attempt else app['latest_run_id']
        run=c.execute('SELECT * FROM runs WHERE id=? AND application_id=?',(run_id,app_id)).fetchone()
        if not run or run['status']!='COMPLETE':raise ValueError('No completed validated document version exists.')
        report=json.loads(run['validation_json'] or '{}')
        if report.get('outcome') not in ('PASS','REVIEW') or any(i.get('severity')=='HARD_FAIL' for i in report.get('issues',[])):raise ValueError('Document validation has not passed.')
        records=[dict(r) for r in c.execute("SELECT * FROM documents WHERE run_id=? AND kind IN ('resume','cover_letter')",(run_id,))]
        if not records:raise ValueError('No validated application documents exist.')
        notes=None if row.get('history_database') else c.execute(
            'SELECT details_json FROM application_queue_notes WHERE applicant_id=? AND job_id=?',
            (owner,app['job_id'])).fetchone()
        note=json.loads(notes['details_json']) if notes else {}
        status=('Applied' if confirmed else 'Submission Uncertain' if attempt else
                'Confirmation pending' if note.get('submission_report') else
                'Not Pursuing' if note.get('not_pursuing') else row.get('display_status') or
                ('Documents Ready' if app['status']=='READY' else 'Validated documents - review needed'))
        cfg=json.loads(run['configuration_json'])
        from .manual_opportunity import manual_destination, official_review_destination, public_link
        url=(row.get('review_destination') or {}).get('url')
        label='Official application link (saved)'
        original=''
        obs=c.execute('SELECT payload_json FROM job_observations WHERE id=? AND job_id=?',
                      (cfg.get('source_observation_id'),app['job_id'])).fetchone()
        if obs:
            from .models import DiscoveredJob
            from .posting_review import reviewed_postings,observation_review,reviewed_manual_job
            job=DiscoveredJob.model_validate_json(obs[0])
            original=public_link(job.provenance.get('discovery_url') or job.job_url)
            review=observation_review(reviewed_postings(engine.workspace,owner),{'observation_id':cfg['source_observation_id'],'job_id':app['job_id']},job)
            effective=reviewed_manual_job(job,review)
            official=official_review_destination(effective)
            manual=manual_destination(effective)
            if official:
                url=url or official['url']
            elif manual and manual.get('verified'):
                url=url or manual['url']
                label='Verified manual application link (saved)'
        manual=row.get('manual_destination') or {}
        if not url and manual.get('verified'):
            url=manual['url']
            label='Verified manual application link (saved)'
        if not url:
            session=c.execute('SELECT destination_url FROM employer_sessions WHERE application_id=? AND document_run_id=? '
                              'ORDER BY created_at DESC LIMIT 1',(app_id,run_id)).fetchone()
            url=session['destination_url'] if session else None
        url=public_link(url) or (public_link(app['url']) if not obs else '') or 'Unavailable'
        return dict(app),dict(run),records,cfg,status,url,note,dict(confirmed) if confirmed else None,db.parent,label,original

def sync_package(engine,owner,row):
    app,run,records,cfg,status,url,note,confirmed,source_root,label,original=_source(engine,owner,row)
    root=engine.workspace.application_folders
    identity={'environment':engine.workspace.environment,'applicant_id':owner,'application_id':app['id'],'source_workspace':str(source_root)}
    sources={};missing=[]
    for record in records:
        path=safe(source_root/record['relative_path'],source_root)
        if (not path.is_relative_to(source_root/'applications'/owner/app['id'])
            or not path.is_file() or path.suffix.lower() not in {'.docx','.pdf'} or sha(path)!=record['sha256']):
            raise ValueError('A canonical document differs from its validated run; package not synchronized.')
        sources[record['kind']+path.suffix.lower()]=(path,record['sha256'],'canonical_validated_document')
        if path.suffix.lower()=='.pdf':continue
        proof=cfg.get('layout_verification',{}).get(record['kind'],{})
        sidecar=path.parent/'layout'/record['kind']/'pdf-proof.json'
        if sidecar.is_file():
            safe(sidecar,source_root)
            alternate=json.loads(sidecar.read_text(encoding='utf-8'))
            if alternate.get('docx_sha256')==record['sha256']:proof=alternate
        pdf=Path(proof.get('pdf') or path.with_suffix('.pdf'))
        if not pdf.is_absolute():pdf=source_root/pdf
        if (proof.get('status')=='rendered' and proof.get('text_matches') and proof.get('docx_unchanged') and
            proof.get('docx_sha256')==record['sha256'] and proof.get('pdf_sha256') and pdf.is_relative_to(path.parent)):
            safe(pdf,source_root)
            data=pdf.read_bytes() if pdf.is_file() else b''
            if data.startswith(b'%PDF-') and data.rstrip().endswith(b'%%EOF') and hashlib.sha256(data).hexdigest()==proof['pdf_sha256']:
                sources[record['kind']+'.pdf']=(pdf,proof['pdf_sha256'],'verified_pdf_from_validated_docx')
                continue
        missing.append(record['kind']+'.pdf has no available copy with matching validation evidence.')
    with publication(root):
        if _source(engine,owner,row)[1]['id']!=run['id']:
            raise ValueError('The validated document version changed. Reopen its folder to refresh it.')
        company_limit=min(52,max(12,144-windows_units(str(root))-26))
        company=safe(root/component(app['company'],company_limit),root);company.mkdir(exist_ok=True)
        role_limit=144-windows_units(str(company))-1
        if role_limit<24:raise ValueError('Project path is too long for safe application folders.')
        role=component(app['title'],role_limit-12)
        fingerprint=hashlib.sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()[:10]
        options=[company/role,company/(role+'-'+fingerprint)]
        folder=None
        for option in options:
            safe(option,root);marker=option/'.package.json'
            if marker.is_file() and json.loads(marker.read_text(encoding='utf-8')).get('identity')==identity:folder=option;break
        if folder is None:folder=next((p for p in options if not p.exists()),None)
        if folder is None:raise ValueError('Application folder collision; existing files were preserved.')
        folder.mkdir(exist_ok=True);marker=safe(folder/'.package.json',root)
        old=json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {}
        version=safe(folder/'.versions'/run['id'],root);version.mkdir(parents=True,exist_ok=True)
        files={}
        for key,(source,digest,validation) in sources.items():
            kind,suffix=key.split('.');name=filename(folder,app['company'],app['title'],kind,run['id'],'.'+suffix)
            data=source.read_bytes()
            if hashlib.sha256(data).hexdigest()!=digest:raise ValueError('Source changed during copy.')
            frozen=safe(version/name,root)
            if frozen.exists() and sha(frozen)!=digest:raise ValueError('A frozen package version differs; no overwrite permitted.')
            target=safe(folder/name,root)
            allowed={digest,old.get('files',{}).get(name,{}).get('sha256'),old.get('pending',{}).get(name)}
            if target.exists() and sha(target) not in allowed:raise ValueError('A copied application document has local edits.')
            atomic(frozen,data,root)
            files[name]={'sha256':digest,'source':str(source.relative_to(source_root)),'validation':validation}
        obsolete=(old.get('files',{}).keys() | old.get('pending',{}).keys())-files.keys()
        for name in obsolete:
            if Path(name).name!=name or name in {'.','..'}:raise ValueError('Invalid document filename in the copy manifest.')
            path=safe(folder/name,root)
            allowed={old.get('files',{}).get(name,{}).get('sha256'),old.get('pending',{}).get(name)}
            if path.exists() and sha(path) not in allowed:raise ValueError('A copied application document has local edits.')
        pending={**old.get('pending',{}),**{name:entry['sha256'] for name,entry in files.items()}}
        atomic(marker,json.dumps({**old,'identity':identity,'pending':pending}).encode(),root)
        for name in files:
            atomic(folder/name,(version/name).read_bytes(),root)
        for name in obsolete:
            safe(folder/name,root).unlink(missing_ok=True)
        details=[f'Employer: {app["company"]}',f'Exact position: {app["title"]}',f'{label}: {url}']
        if original and original!=url:
            details.append('Original listing: '+original)
        details.extend([f'Current application status: {status}',f'Application created: {app["created_at"]}',f'Application updated: {app["updated_at"]}',f'Documents validated: {run["finished_at"]}',f'Document version: {run["id"]}'])
        if confirmed:details.append('Submitted: '+confirmed['submitted_at'])
        if note.get('not_pursuing'):
            decision=note['pursuit_decisions'][-1]
            details+=['Applicant decision: Not Pursuing','Reason: '+(decision['reason'] or 'No reason supplied'),'Decision date: '+decision['at']]
        if missing:details+=['','PDF availability:',*missing]
        atomic(folder/'Application_Details.txt',('\n'.join(details)+'\n').encode('utf-8'),root)
        manifest={'identity':identity,'run_id':run['id'],'files':files,'missing':missing}
        atomic(marker,json.dumps(manifest,indent=2,sort_keys=True).encode('utf-8'),root)
        return folder

def backfill(engine,owner,rows=None):
    if rows is None:
        from .application_queue import history_rows
        with engine.db.connect() as c:
            apps=[dict(r) for r in c.execute('SELECT id application_id FROM applications WHERE applicant_id=?',(owner,))]
        rows=apps+history_rows(engine,owner)
    result=[]
    for row in rows:
        if row.get('candidate'):continue
        try:result.append({'application':row['application_id'],'folder':str(sync_package(engine,owner,row)),'status':'copied'})
        except (ValueError,OSError,KeyError,sqlite3.Error) as exc:result.append({'application':row['application_id'],'status':'held','reason':str(exc)})
    return result
