"""Bounded preparation helpers for approved document formats and narrative answers."""
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .answer_bank import question_meaning, review_only
from .documents import windows_units
from .models import Draft


FIELD_DESCRIPTION = r"""
const fieldDescription=e=>{
  const linked=(e.getAttribute('aria-describedby')||'').split(/\s+/)
    .map(id=>document.getElementById(id)?.textContent||'').join(' ').trim();
  if(linked||e.tagName!=='TEXTAREA')return linked.slice(0,1600);
  let prior=e.previousElementSibling;
  if(!prior&&e.parentElement?.children.length===1&&!e.parentElement.matches('form,fieldset'))
    prior=e.parentElement.previousElementSibling;
  const parts=[];
  while(prior&&parts.length<3&&prior.matches('p,ul,ol,div')&&visible(prior)&&
        !prior.querySelector('input,select,textarea,button,[role=combobox],[role=listbox]')){
    parts.unshift(prior.innerText);prior=prior.previousElementSibling;
  }
  return parts.join(' ').trim().slice(0,1600);
};
"""


DOCUMENT_MIME = {'.pdf': 'application/pdf', '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}

ASHBY_PUBLIC_QUERIES = {}   # captured vendor query fingerprints are not published


def ashby_application_route(url):
    route = urlsplit(url)
    if (route.scheme, route.netloc) != ('https', 'jobs.ashbyhq.com'):
        return None
    path = re.fullmatch(r'/([a-zA-Z0-9_-]+)/([a-f0-9-]{36})(?:/application)?/?', route.path)
    return path.groups() if path else None


def ashby_public_form_read(request, entry_url, frame):
    """Ashby loads the blank form via two fixed GraphQL reads over POST."""
    identity = ashby_application_route(entry_url)
    if not identity:
        return None
    board, requisition = identity
    prefix = 'https://jobs.ashbyhq.com/api/non-user-graphql?op='
    if request.method != 'POST' or not request.url.startswith(prefix) or request.frame != frame:
        return None
    operation = request.url.removeprefix(prefix)
    query_hash = ASHBY_PUBLIC_QUERIES.get(operation)
    if not query_hash:
        return None
    data = request.post_data
    if not data or len(data) > 20000:
        return None
    try:
        payload = json.loads(data)
        query = payload['query']
        variables = {'organizationHostedJobsPageName': board}
        if operation == 'ApiJobPosting':
            variables['jobPostingId'] = requisition
        else:
            variables['searchContext'] = 'JobPosting'
        if (payload != {'operationName': operation, 'variables': variables, 'query': query}
                or hashlib.sha256(query.encode()).hexdigest() != query_hash):
            return None
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    return json.dumps(payload)


def attachment_kind(field):
    if field['type'] != 'file':
        return None
    label = re.sub(r'[^a-z0-9]+', ' ', field['label'].casefold()).strip()
    resume = bool(re.search(r'\b(?:resume|cv|curriculum vitae)\b', label))
    cover = bool(re.search(r'\bcover letter\b', label))
    if resume or cover:
        return ('resume' if resume else 'cover_letter') if resume != cover else None
    # Some accessible upload controls say only "Attach" or "Choose file".
    native = re.sub(r'[^a-z0-9]+', '', field.get('native_name', '').casefold())
    return {'resume': 'resume', 'cv': 'resume', 'coverletter': 'cover_letter',
            'systemfieldresume': 'resume'}.get(native)


def attachment_first(fields, details):
    fields = sorted(fields, key=lambda field: {'resume': 0, 'cover_letter': 1}.get(attachment_kind(field), 2))
    details['cover_letter_requested'] = details.get('cover_letter_requested', False) or any(
        attachment_kind(field) == 'cover_letter' or (narrative_question(field) or ('',))[0] == 'cover_letter'
        for field in fields
    )
    return fields


def accepts_file(field, path):
    accepted = {part.strip().casefold() for part in field.get('accept', '').split(',') if part.strip()}
    suffix = Path(path).suffix.casefold()
    mime = DOCUMENT_MIME.get(suffix)
    mime = mime or mimetypes.guess_type(str(path))[0] or ''
    return not accepted or bool(accepted & {suffix, mime, mime.split('/')[0] + '/*'})


def set_prepared_file(locator, path, *, data=None):
    """Give Chromium the identical named file when it cannot read a long Windows path."""
    path = Path(path)
    if os.name == 'nt' and windows_units(str(path.absolute())) > 259:
        mime = DOCUMENT_MIME.get(path.suffix.casefold(), 'application/octet-stream')
        locator.set_input_files({'name':path.name, 'mimeType':mime,
                                 'buffer':path.read_bytes() if data is None else data})
    else:
        locator.set_input_files(str(path))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def same_posting_description(first, second):
    """Tolerate whitespace and old UTF-8 smart punctuation decoded as CP1252."""
    def canonical(text):
        for mark in '–—‘’“”…':
            text = text.replace(mark.encode('utf-8').decode('cp1252',errors='replace'), mark)
        return ' '.join(text.split())
    return canonical(first) == canonical(second)


def attachment_path(engine, session, details, field, kind, paths, *, render=False):
    """Reuse an immutable PDF variant or render the pinned DOCX in a separate folder."""
    from .documents import named_document_kind, verify_word_layout
    if kind not in paths:
        raise ValueError('No validated document is available for this attachment field.')
    source = paths[kind]
    variants = details.get('document_variants', {})
    variant = variants.get(kind)
    if not variant and accepts_file(field, source):
        return source
    if source.suffix.casefold() != '.docx' or not accepts_file(field, source.with_suffix('.pdf')):
        raise ValueError('The prepared file type is excluded by this upload control.')
    pinned = next((item['sha256'] for item in details['documents'] if item['kind'] == kind), None)
    if not pinned or digest(source) != pinned:
        raise ValueError('Approved document bytes changed before PDF selection.')
    named = named_document_kind(source) == kind
    if named:
        folder = source.parent / 'layout' / kind
        derived = existing = source.with_suffix('.pdf')
    else:
        existing = source.parent / 'layout' / source.stem / 'rendered.pdf'
        folder = source.parent / 'layout' / ('upload-' + kind) / session['id']
        derived = folder / source.with_suffix('.pdf').name

    def valid(path, proof):
        return (path.is_file() and path.resolve() == path and proof.get('docx_sha256') == pinned
                and proof.get('pdf_sha256') == digest(path))

    if variant:
        if not valid(derived, variant):
            raise ValueError('Pinned PDF changed or disappeared; no replacement was attempted.')
        return derived
    if not render or kind in details.get('upload_attempts', {}):
        raise ValueError('No verified PDF for this attachment; a prior selection must not be repeated.')
    run = engine.db.run(session['document_run_id'], session['applicant_id'])
    config = json.loads(run['configuration_json'])
    proof = config.get('layout_verification', {}).get(kind, {})
    path = existing
    sidecar = folder / 'pdf-proof.json'
    if named and sidecar.exists() and not valid(path, proof):
        if sidecar.resolve() != sidecar:
            raise ValueError('PDF validation record is outside the owned document package.')
        proof = json.loads(sidecar.read_text(encoding='utf-8'))
    rendered = False
    if not valid(path, proof):
        if named and (path.exists() or sidecar.exists()):
            raise ValueError('The named PDF has no matching validation record; no replacement was attempted.')
        path = derived if named else folder / 'rendered.pdf'
        if path.resolve() != path or derived.resolve() != derived:
            raise ValueError('PDF conversion destination is not in the owned document package.')
        proof = verify_word_layout(source, output_folder=folder)
        rendered = True
    limit = 1
    if kind == 'resume' and run.get('draft_json'):
        limit = Draft.model_validate_json(run['draft_json']).page_target
    if (proof.get('status') != 'rendered' or not proof.get('text_matches') or not proof.get('docx_unchanged')
        or not 0 < proof.get('pages', 0) <= limit or not valid(path, proof) or digest(source) != pinned):
        raise ValueError('A PDF could not be validated against the approved document; no file selected.')
    # Distinct names let the live attachment UI identify resume and letter
    # independently, even when the renderer uses the same output basename.
    data = path.read_bytes()
    if (hashlib.sha256(data).hexdigest()!=proof['pdf_sha256'] or not data.startswith(b'%PDF-')
        or not data.rstrip().endswith(b'%%EOF') or derived.resolve()!=derived):
        raise ValueError('PDF bytes failed final validation; no file selected.')
    folder.mkdir(parents=True,exist_ok=True)
    if not derived.exists():
        with derived.open('xb') as stream:
            stream.write(data)
    if not valid(derived,proof):
        raise ValueError('Prepared PDF copy differs from the validated output.')
    if named and rendered:
        # Preserve the verified conversion when a later, explicitly reopened session reuses this run.
        keys = ('status','text_matches','docx_unchanged','pages','docx_sha256','pdf_sha256')
        with sidecar.open('x', encoding='utf-8') as stream:
            json.dump({key:proof[key] for key in keys}, stream)
    details.setdefault('document_variants', {})[kind] = {'docx_sha256': pinned, 'pdf_sha256': proof['pdf_sha256']}
    return derived


def narrative_question(field):
    """Recognize open motivation/fit prompts without turning them into general instructions."""
    label = field.get('label', '')
    context = field.get('context_label', '')
    description = field.get('description', '')
    prompt = ' '.join((label + ' ' + context + ' ' + description).split())
    examples_only = (not field.get('required') and not re.search(r'\b(?:and|all|each)\b',label,re.I)
                     and re.search(r'\b(?:things like|for example|such as|you may include)\b',description,re.I))
    job_change = r'\b(?:why (?:you.re|you are) looking|why (?:are )?you (?:left|leaving)|reason for leaving)\b'
    if (field.get('type') != 'textarea' or field.get('security_code') or question_meaning(label)
        or review_only(prompt) or re.search(r'\b(?:pronouns?|privacy|disclos|date of birth|salary|sponsor|years of experience|certification|work authorization|i acknowledge)\w*\b', prompt, re.I)
        or re.search(job_change,label,re.I) or (not examples_only and re.search(job_change,prompt,re.I))):
        return None
    if re.fullmatch(r'(?:paste (?:in )?(?:your )?|your )?cover letter[\s:]*',label,re.I):
        return 'cover_letter', ()
    if re.search(r'\b(?:why (?:are you|you.re|you are|do you|would you) (?:interested|(?:want|wish|like) to (?:join|work|apply)|applying)|what (?:interests|excites|attracts|motivates) you|'
                          r'(?:describe|tell us about|explain|share) your (?:interest|motivation|fit)|'
                          r'(?:interest|motivation) (?:in|for) (?:this|the)|what makes you a (?:good|strong) fit)\b', prompt, re.I):
        return 'motivation', ()
    if re.search(r'\b(?:describe|tell us about|summarize|share) your (?:professional |relevant )?experience (?:with|in|using)\b', label, re.I):
        from .qualification import SKILLS
        skills = tuple(pattern for pattern in SKILLS.values() if re.search(pattern, label, re.I))
        if skills:
            return 'experience', skills
    return None


class NarrativeAnswers:
    """Reuse prose already written for this employer with its original citations."""
    def __init__(self, engine, session, profile, *, enabled=True):
        self.engine, self.session, self.profile = engine, session, profile
        self.enabled = enabled
        self.draft = None
        self.loaded = False

    def answer(self, field, base):
        topic = narrative_question(field)
        if (not self.enabled or base.get('classification') != 'Needs Attention' or not topic
            or base.get('reason') != 'No approved answer. Review this question in the browser; no response was invented.'):
            return base
        if not self.loaded:
            self.loaded = True
            self.draft = self._validated_letter()
        if not self.draft:
            return base
        purpose, skills = topic
        if purpose=='cover_letter':
            text='\n\n'.join(paragraph for paragraph,_ in self.draft)
            if len(text)>min(field.get('maxlength') or 6000,6000):
                return base
            return {'classification':'Verified','source':'validated cover letter and Career Bank',
                'source_type':'grounded_narrative','value':text,
                'fact_ids':list(dict.fromkeys(fid for _,ids in self.draft for fid in ids))}
        cap = min(field.get('maxlength') or 1700, 2200)
        stated = re.search(r'(?:max(?:imum)?(?: of)?|up to|under|no more than)\s+(\d{1,4})\s*(words|characters)',
                           field['label'] + ' ' + field.get('description', ''), re.I)
        word_cap = 250
        if stated:
            if stated[2].lower() == 'characters':
                cap = min(cap, int(stated[1]))
            else:
                word_cap = min(word_cap, int(stated[1]))
        paragraphs = self.draft if purpose=='motivation' else [(text, ids) for text, ids in self.draft[1:]
                                                               if all(re.search(pattern,text,re.I) for pattern in skills)]
        chosen = []
        for text, citations in paragraphs:
            proposed = '\n\n'.join([*(part[0] for part in chosen), text])
            if len(proposed) <= cap and len(proposed.split()) <= word_cap:
                chosen.append((text, citations))
        if not chosen:
            return base
        text = '\n\n'.join(part[0] for part in chosen)
        # The opening carries the employer/role rationale. Short fields may use
        # that paragraph alone, but never submit detached experience as motivation.
        if (purpose=='motivation' and chosen[0] != self.draft[0]) or len(text.split()) < min(24, word_cap):
            return base
        return {'classification': 'Verified', 'source': 'validated cover letter and Career Bank',
                'source_type': 'grounded_narrative', 'value': text,
                'fact_ids': list(dict.fromkeys(fid for _, ids in chosen for fid in ids))}

    def _validated_letter(self):
        from .evidence import load_facts
        from .validation import validate_draft
        db = self.engine.db
        owner = self.session['applicant_id']
        try:
            run = db.run(self.session['document_run_id'], owner)
            if not run.get('reviewed_by') or not run.get('draft_json'):
                return None
            revision, facts = load_facts(self.engine.workspace, db, owner)
            if revision != run['revision_id'] or json.loads(run['validation_json'])['outcome'] == 'HARD_FAIL':
                return None
            draft = Draft.model_validate_json(run['draft_json'])
            if validate_draft(draft, self.profile, facts).outcome == 'HARD_FAIL':
                return None
            app = db.application(self.session['application_id'], owner)
            job = db.application_job(app['id'], owner)
            config = json.loads(run['configuration_json']).get('job_snapshot', {})
            if not config.get('description') or (config.get('company'), config.get('title')) != (app['company'], app['title']):
                return None
            if job and job.description and not same_posting_description(config['description'], job.description):
                return None
            paragraphs = []
            for claim in draft.letter:
                text = re.sub(r'^\s*(?:dear|hello) [^\n,:]+[,:]\s*', '', claim.text, flags=re.I)
                text = re.sub(r'\s*(?:sincerely|best regards|kind regards|yours truly)\s*,?\s*(?:\n.*)?$', '', text, flags=re.I)
                text = re.sub(r'\s*(?:Thank you for (?:your time and )?(?:your )?consideration|Thank you for considering my application)\.?\s*$', '', text, flags=re.I).strip()
                if text and text not in (old for old, _ in paragraphs):
                    paragraphs.append((text, claim.fact_ids))
            if paragraphs and app['company'].casefold() in paragraphs[0][0].casefold():
                return paragraphs
        except (KeyError, ValueError, OSError, TypeError):
            return None
        return None
