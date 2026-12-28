"""One ATS-friendly Word template and database-derived per-applicant Excel reports.

V1 formatting concepts adapted: python-docx, Arial, real paragraphs/bullets,
contact block, controlled margins. No V1 paths, parser or side effects retained.
"""
from datetime import datetime
from copy import deepcopy
from functools import cache
import hashlib
import json
from pathlib import Path
import os
import re
import subprocess
import sys
import base64
import threading
from uuid import uuid4
from zipfile import ZipFile

# Independent jobs can draft concurrently. Native Word and the shared workbook
# are process-local resources; serialize their short, bounded critical sections.
WORD_RENDER_LOCK = threading.RLock()
_EXCEL_LOCK = threading.RLock()

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Inches, Pt, RGBColor
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.table import Table, TableStyleInfo



TEMPLATE_VERSION = "approved-engineering-reference-v2"


def template_metadata(workspace, profile):
    """Applicant-bound visual reference; never an accomplishment source."""
    settings = workspace.settings()
    if not settings.resume_template or settings.resume_template_applicant != profile.id:
        return {"version": "ats-arial-letter-v1"}
    path = workspace.path(settings.resume_template)
    if not path.is_file() or not settings.resume_template_sha256:
        raise ValueError("The approved resume template and its SHA-256 must be configured and present.")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual != settings.resume_template_sha256:
        raise ValueError("Approved resume template changed; review it before preparing documents.")
    return {"version": TEMPLATE_VERSION, "relative_path": settings.resume_template, "sha256": actual}


def resume_from_reference(path, expected_sha256, profile, draft):
    """Clone paragraph components and patch body/core XML, preserving design parts.

    Returns original package entries and just the changed parts. No illustrative
    summary, contact, skill, date or accomplishment is used as factual input.
    """
    data = Path(path).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected_sha256:
        raise ValueError("Approved resume template hash mismatch.")
    import io
    from lxml import etree
    with ZipFile(io.BytesIO(data)) as archive:
        entries = [(info, archive.read(info.filename)) for info in archive.infolist()]
    parts = {info.filename: content for info, content in entries}
    document = parse_xml(parts["word/document.xml"])
    body = document.find(qn("w:body"))
    prototypes = body.findall(qn("w:p"))
    if len(prototypes) != 28 or body.findall(qn("w:tbl")) or document.xpath("//w:txbxContent"):
        raise ValueError("Approved resume reference does not match its reviewed single-column component contract.")
    for child in list(body):
        if child.tag != qn("w:sectPr"):
            body.remove(child)

    def paragraph(index, values):
        original = prototypes[index]
        result = deepcopy(original)
        runs = original.findall(qn("w:r"))
        for child in list(result):
            if child.tag != qn("w:pPr"):
                result.remove(child)
        for text, prototype_run in values:
            run = deepcopy(runs[min(prototype_run, len(runs)-1)]) if runs else OxmlElement("w:r")
            for child in list(run):
                if child.tag != qn("w:rPr"):
                    run.remove(child)
            for position, piece in enumerate(text.split("\t")):
                if position:
                    run.append(OxmlElement("w:tab"))
                if piece:
                    node = OxmlElement("w:t")
                    node.set(qn("xml:space"), "preserve")
                    node.text = piece
                    run.append(node)
            result.append(run)
        body.insert(len(body)-1, result)
        return result

    def heading(index, text):
        paragraph(index, [(text, 0)])

    def bullet(text):
        paragraph(9, [("\u2022  ", 0), (text, 1)])

    heading(0, profile.name.upper())
    contact = "  |  ".join(v for v in (profile.location, profile.phone, profile.email) if v)
    if contact:
        heading(1, contact)
    relationship_changes = {}
    if profile.github or profile.linkedin:
        line = paragraph(2, [])
        relpath = "word/_rels/document.xml.rels"
        relationships = parse_xml(parts[relpath])
        def profile_run(label):
            run = deepcopy(prototypes[2].find(qn("w:r")))
            for child in list(run):
                if child.tag != qn("w:rPr"):run.remove(child)
            text = OxmlElement("w:t");text.set(qn('xml:space'),'preserve');text.text=label;run.append(text)
            return run
        links=[(profile.linkedin,profile.linkedin),(profile.github,profile.github.removeprefix('https://'))]
        for index,(url,label) in enumerate((item for item in links if item[0])):
            if index:line.append(profile_run('  |  '))
            identifier = 'rIdProfile' + uuid4().hex
            etree.SubElement(relationships, "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship",
                Id=identifier, Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
                Target=profile_url(url), TargetMode="External")
            link = OxmlElement("w:hyperlink");link.set(qn("r:id"),identifier)
            link.append(profile_run(label));line.append(link)
        relationship_changes[relpath] = etree.tostring(relationships,xml_declaration=True,encoding="UTF-8",standalone=True)
    heading(3, draft.summary.text)
    heading(4, "TECHNICAL SKILLS")
    data_skills, tools = [], []
    for claim in draft.skills:
        target = data_skills if re.search(r"SQL|Python|Teradata|pandas|NumPy|ETL|ELT|data |pipelines?", claim.text, re.I) else tools
        target.append(claim.text)
    for index, label, skills in ((5, "Languages & Data:  ", data_skills), (6, "Engineering Tools:  ", tools)):
        if skills:
            paragraph(index, [(label, 0), (", ".join(skills), 1)])
    if draft.experience:
        heading(7, "PROFESSIONAL EXPERIENCE")
        roles = {r.employer.casefold(): r for r in profile.roles}
        for experience in draft.experience:
            role = roles[experience.employer.casefold()]
            text = "  |  ".join(v for v in (role.title, role.employer, role.location) if v)
            paragraph(8, [(text, 0), ("\t" + role.dates, 1)] if role.dates else [(text, 0)])
            for claim in experience.bullets:
                bullet(claim.text)
    if draft.projects:
        heading(15, "SELECTED ENGINEERING PROJECTS")
        for project in draft.projects:
            heading(16, project.name + "  |  Personal Project")
            for claim in project.bullets:
                bullet(claim.text)
    if profile.education:
        heading(26, "EDUCATION")
        for record in profile.education:
            # Keep the year beside the degree; a full degree + institution + GPA
            # can otherwise reach the right tab and merge the GPA/year in PDF text.
            paragraph(27, [(record.degree, 0), ("\t" + record.year, 1)] if record.year else [(record.degree, 0)])
            institution = record.school + ("  |  GPA " + record.gpa if record.gpa else "")
            paragraph(27, [(institution, 0)])
    core = parse_xml(parts["docProps/core.xml"])
    namespaces = {"dc": "http://purl.org/dc/elements/1.1/", "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"}
    for prefix, local, value in (("dc", "title", profile.name + " Resume"), ("dc", "creator", profile.name),
                                  ("dc", "subject", ""), ("dc", "description", ""), ("cp", "keywords", ""),
                                  ("cp", "lastModifiedBy", "AI Job Engine")):
        tag = "{" + namespaces[prefix] + "}" + local
        node = core.find(tag)
        if node is None:
            from lxml import etree
            node = etree.SubElement(core, tag)
        node.text = value
    from lxml import etree
    changed = {**relationship_changes, "word/document.xml": etree.tostring(document, xml_declaration=True, encoding="UTF-8", standalone=True),
               "docProps/core.xml": etree.tostring(core, xml_declaration=True, encoding="UTF-8", standalone=True)}
    app = parse_xml(parts["docProps/app.xml"])
    # Do not copy the reference's illustrative page/statistics properties.
    for local in ("Pages", "Words", "Characters", "CharactersWithSpaces", "Lines", "Paragraphs"):
        node = app.find("{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}" + local)
        if node is not None:
            node.text = "0"
    changed["docProps/app.xml"] = etree.tostring(app, xml_declaration=True, encoding="UTF-8", standalone=True)
    return entries, changed


def save_reference_resume(path, template_path, template_sha256, profile, draft):
    entries, changed = resume_from_reference(template_path, template_sha256, profile, draft)
    temporary = path.with_name(uuid4().hex[:16] + ".tmp.docx")
    try:
        with ZipFile(temporary, "w") as archive:
            for info, content in entries:
                archive.writestr(info, changed.get(info.filename, content))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def verify_word_layout(path, *, timeout=60, output_folder=None):
    with WORD_RENDER_LOCK:
        if output_folder is not None:
            return _verify_word_layout(path, timeout=timeout, output_folder=output_folder)
        return _verify_word_layout(path, timeout=timeout)


def _verify_word_layout(path, *, timeout=60, output_folder=None):
    """Native Word pagination/text/PDF, optional and fail-visible on Windows.

    No font shrinking or word-count page estimate. Only a new empty automation
    instance is used; user documents and the source DOCX are never saved/changed.
    """
    if sys.platform != "win32":
        return {"status": "unavailable", "reason": "Native Word rendering is available only on Windows."}
    path = Path(path).resolve()
    kind = named_document_kind(path)
    folder = Path(output_folder).resolve() if output_folder else path.parent / "layout" / (kind or path.stem)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "worker.json").unlink(missing_ok=True)
    script = r'''
$ErrorActionPreference = 'Stop'
$word = $null; $doc = $null; $owns = $false
try {
    [Console]::Error.WriteLine('Creating Word automation instance')
    $word = New-Object -ComObject Word.Application
    [Console]::Error.WriteLine('Word created; checking document ownership')
    if ($word.Documents.Count -ne 0) { throw 'Refusing a Word instance containing user documents.' }
    $owns = $true
    $word.Visible = $false; $word.DisplayAlerts = 0; $word.AutomationSecurity = 3
    [Console]::Error.WriteLine('Opening read-only input: '+$env:AI_JOB_LAYOUT_INPUT)
    $doc = $word.Documents.Open($env:AI_JOB_LAYOUT_INPUT,$false,$true,$false)
    Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices; public class AJEWordProcess { [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid); }'
    [uint32]$workerPid = 0
    [void][AJEWordProcess]::GetWindowThreadProcessId([IntPtr]$word.ActiveWindow.Hwnd,[ref]$workerPid)
    $workerProcess = Get-Process -Id $workerPid
    @{pid=$workerPid;start_ticks=$workerProcess.StartTime.ToUniversalTime().Ticks} | ConvertTo-Json -Compress | Set-Content -LiteralPath (Join-Path $env:AI_JOB_LAYOUT_OUTPUT 'worker.json') -Encoding UTF8
    [Console]::Error.WriteLine('Repaginating')
    $doc.Repaginate()
    [Console]::Error.WriteLine('Repaginated; computing page count')
    $pages = $doc.ComputeStatistics(2)
    [Console]::Error.WriteLine('Page count computed; exporting PDF')
    $pdf = Join-Path $env:AI_JOB_LAYOUT_OUTPUT 'rendered.pdf'
    $text = Join-Path $env:AI_JOB_LAYOUT_OUTPUT 'word-text.txt'
    # A Join-Path PSObject must be unwrapped to a BSTR for Word's COM API.
    $doc.ExportAsFixedFormat([string]$pdf,17)
    [Console]::Error.WriteLine('PDF exported')
    [IO.File]::WriteAllText($text,$doc.Content.Text,[Text.UTF8Encoding]::new($false))
    @{status='rendered';renderer='Microsoft Word';pages=$pages;pdf=$pdf;text=$text} | ConvertTo-Json -Compress
}
finally {
    if ($null -ne $doc) { $doc.Close([ref]0); [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($doc) }
    if ($null -ne $word -and $owns -and $word.Documents.Count -eq 0) { $word.Quit([ref]0); [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($word) }
}
'''
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    alias = None
    try:
        word_input = path
        if kind and windows_units(str(path)) > 240:
            word_input = path.with_name('render-' + uuid4().hex[:12] + '.docx')
            os.link(path, word_input)
            alias = word_input
        environment = {**os.environ, "AI_JOB_LAYOUT_INPUT": str(word_input), "AI_JOB_LAYOUT_OUTPUT": str(folder)}
        script_path = folder / "render.ps1"
        script_path.write_text(script, encoding="utf-8-sig")
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        # Execute the engine's fixed script in memory. The saved script is an
        # audit copy, so Word verification does not depend on file-script policy.
        from base64 import b64encode
        command = b64encode(script.encode('utf-16-le')).decode('ascii')
        result = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-EncodedCommand", command],
                                env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                                startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE)
        (folder / "renderer.log").write_bytes(result.stderr)
        if result.returncode:
            return {"status": "unavailable", "reason": "Word rendering failed; inspect the DOCX manually."}
        payload = json.loads(result.stdout.decode("utf-8-sig"))
        expected = " ".join(p.text for p in Document(path).paragraphs)
        actual = Path(payload["text"]).read_text(encoding="utf-8-sig")
        canonical = lambda text: re.sub(r"\s+", " ", text.replace("\u2022", " ")).strip()
        payload["text_matches"] = canonical(expected) == canonical(actual)
        payload["docx_unchanged"] = hashlib.sha256(path.read_bytes()).hexdigest() == before
        pdf = Path(payload['pdf'])
        if pdf.is_file() and pdf.resolve() == folder / 'rendered.pdf':
            data = pdf.read_bytes()
            if data.startswith(b'%PDF-') and data.rstrip().endswith(b'%%EOF'):
                payload['pdf_sha256'] = hashlib.sha256(data).hexdigest()
                payload['docx_sha256'] = before
                if kind and payload['text_matches'] and payload['docx_unchanged']:
                    named_pdf = path.with_suffix('.pdf')
                    os.link(pdf, named_pdf)
                    pdf.unlink()
                    payload['pdf'] = str(named_pdf)
        return payload
    except subprocess.TimeoutExpired as error:
        (folder / "renderer.log").write_bytes(error.stderr or b"Word subprocess timed out before producing diagnostics.")
        try:
            worker = json.loads((folder / "worker.json").read_text(encoding="utf-8-sig"))
            cleanup = r'''$p=Get-Process -Id ([int]$env:AI_JOB_LAYOUT_PID) -ErrorAction SilentlyContinue
if ($null -ne $p -and $p.ProcessName -eq 'WINWORD' -and $p.StartTime.ToUniversalTime().Ticks -eq [long]$env:AI_JOB_LAYOUT_START -and -not $p.MainWindowTitle) { Stop-Process -Id $p.Id -Force }'''
            cleanup_environment = {**os.environ, "AI_JOB_LAYOUT_PID": str(int(worker["pid"])),
                                   "AI_JOB_LAYOUT_START": str(int(worker["start_ticks"]))}
            subprocess.run(["powershell.exe", "-NoProfile", "-EncodedCommand", base64.b64encode(cleanup.encode("utf-16le")).decode("ascii")],
                           env=cleanup_environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
                           startupinfo=startup, creationflags=subprocess.CREATE_NEW_CONSOLE)
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            pass  # Never close an unverified process or a visible user window.
        return {"status": "unavailable", "reason": "Word rendering timed out; see layout renderer.log and review pagination."}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return {"status": "unavailable", "reason": "Word rendering unavailable or timed out; pagination requires review."}
    finally:
        if alias is not None:
            alias.unlink(missing_ok=True)


def concise_role(title):
    """Remove work-location suffixes while retaining the actual role/specialization."""
    title=re.sub(r"\s*\((?:remote|hybrid|on[- ]?site)\b[^)]*\)\s*$", "", title, flags=re.I)
    return re.sub(r"\s+[-–—]\s+(?:remote|hybrid|on[- ]?site)\b.*$", "", title, flags=re.I).strip()


def filename_component(value, limit=100):
    value=re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', value)
    value=re.sub(r'\s+', ' ', value).strip(' .') or 'Application'
    if len(value)>limit:
        value=value[:limit].rsplit(' ',1)[0].rstrip(' .-_') or value[:limit]
    if re.fullmatch(r'(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?',value,re.I):value='_'+value
    return value


DOCUMENT_PREFIX = {'resume': 'Resume', 'cover_letter': 'Cover_Letter'}


def named_document_kind(path):
    return next((kind for kind, prefix in DOCUMENT_PREFIX.items() if path.name.startswith(prefix + '_')), None)


def windows_units(value):
    return len(value.encode('utf-16-le')) // 2


@cache
def document_path_limit():
    if os.name == 'nt':
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SYSTEM\CurrentControlSet\Control\FileSystem') as key:
                if winreg.QueryValueEx(key, 'LongPathsEnabled')[0] == 1:
                    return 300
        except OSError:
            pass
    return 259


def document_filename(folder, company, title, kind):
    """Use the full posting title whenever it fits in the versioned folder."""
    def clean(value):
        return re.sub(r'[\s_]+', '_', re.sub(r'[<>:"/\\|?*\x00-\x1f]', ' ', value)).strip(' ._-') or 'Application'

    employer, role = clean(company), clean(title)
    prefix, extension = DOCUMENT_PREFIX[kind] + '_', '.docx'
    budget = min(140, document_path_limit() - windows_units(str(folder.absolute())) - 1)
    stem = employer + '_' + role
    if windows_units(prefix + stem + extension) > budget:
        fingerprint = hashlib.sha256(json.dumps([company, title]).encode()).hexdigest()[:8]
        available = budget - len(prefix + '__' + fingerprint + extension)
        if available < 12:
            raise ValueError('Workspace path is too long for a named application document.')

        def shorten(value, limit):
            return value.encode('utf-16-le')[:limit * 2].decode('utf-16-le', errors='ignore').rstrip(' ._-')

        employer_limit = min(windows_units(employer), max(available // 3, available - windows_units(role)))
        employer = shorten(employer, employer_limit)
        role = shorten(role, available - windows_units(employer))
        stem = employer + '_' + role + '_' + fingerprint
    return prefix + stem + extension


def application_view(workspace, profile, app_id, run_id, company, title, documents):
    """Readable versioned hard-link view; canonical IDs, bytes and history stay put."""
    from uuid import UUID
    UUID(app_id);UUID(run_id)
    base=workspace.home.parent if workspace.home.name=='.local' else workspace.home
    root=base/('Applications' if workspace.environment=='dev' else 'Applications - Production')
    folder=root/(filename_component(profile.name,28)+' - '+profile.id[:8])/(filename_component(company+' - '+concise_role(title),36)+' - '+app_id[:8])/('v-'+run_id[:8])
    current=folder
    while current!=base:
        if current.exists() and current.resolve()!=current.absolute():
            raise ValueError('Readable application folders must not be links or junctions.')
        current=current.parent
    expected={'environment':workspace.environment,'applicant_id':profile.id,'application_id':app_id,'run_id':run_id}
    marker=folder/'.package.json'
    if marker.exists() and any(json.loads(marker.read_text(encoding='utf-8')).get(k)!=v for k,v in expected.items()):
        raise ValueError('Readable folder identity collision; existing files were preserved.')
    folder.mkdir(parents=True,exist_ok=True)
    canonical=workspace.path('applications',profile.id,app_id,run_id)
    result={};records={}
    for kind,path in documents.items():
        path=Path(path)
        if not path.is_relative_to(canonical) or path.resolve()!=path.absolute():
            raise ValueError('Document does not belong to this applicant/application/run.')
        suffix={'resume':' - Resume.docx','cover_letter':' - Cover Letter.docx','overview':' - Overview.txt'}.get(kind)
        if suffix is None:continue
        if kind in DOCUMENT_PREFIX and named_document_kind(path) == kind:
            target = folder / document_filename(folder, company, title, kind)
        else:
            allowance=min(110,240-len(str(folder))-len(' - Cover Letter.docx')-1)
            if allowance<16:raise ValueError('Workspace path is too long for a readable Windows document name.')
            target=folder/(filename_component(company+' - '+concise_role(title),allowance)+suffix)
        if target.exists():
            if target.is_symlink() or not os.path.samefile(path,target):
                raise ValueError('An existing readable document differs; preserve it before publishing this package.')
        else:
            os.link(path,target)  # Same file bytes, not an extra DOCX copy.
        result[kind]=target
        records[kind]={'canonical':str(path.relative_to(workspace.root)),'filename':target.name,'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
    temporary=marker.with_name('.package.'+uuid4().hex+'.tmp')
    try:
        temporary.write_text(json.dumps({**expected,'documents':records},indent=2),encoding='utf-8');os.replace(temporary,marker)
    finally:temporary.unlink(missing_ok=True)
    return result


def profile_url(value):
    from urllib.parse import urlsplit
    url=value if '://' in value else 'https://'+value
    parsed=urlsplit(url)
    if parsed.scheme not in {'http','https'} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Profile links must be HTTP(S) URLs without embedded credentials.')
    return url


def add_profile_hyperlink(paragraph, url, label=None):
    from docx.opc.constants import RELATIONSHIP_TYPE
    identifier=paragraph.part.relate_to(profile_url(url),RELATIONSHIP_TYPE.HYPERLINK,is_external=True)
    link=OxmlElement('w:hyperlink');link.set(qn('r:id'),identifier)
    run=OxmlElement('w:r');properties=OxmlElement('w:rPr')
    color=OxmlElement('w:color');color.set(qn('w:val'),'243746');properties.append(color)
    size=OxmlElement('w:sz');size.set(qn('w:val'),'19');properties.append(size);run.append(properties)
    text=OxmlElement('w:t');text.text=label or url.removeprefix('https://');run.append(text);link.append(run);paragraph._p.append(link)


def base_document(profile, *, business_letter=False):
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.5), Inches(11)
    section.top_margin = section.bottom_margin = Inches(0.6)
    section.left_margin = section.right_margin = Inches(0.7)
    for name in ("Normal", "Title", "Heading 1", "Heading 2", "List Bullet"):
        style = document.styles[name]
        style.font.name = "Arial"
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            style.element.get_or_add_rPr().get_or_add_rFonts().attrib.pop(qn("w:" + attribute), None)
        style.font.color.rgb = RGBColor(0, 0, 0)
        style.font.size = Pt(10.5)
        style.paragraph_format.space_after = Pt(4)
    document.styles["Normal"].paragraph_format.line_spacing = 1.0
    document.styles["Title"].font.size = Pt(14 if business_letter else 19)
    if business_letter:
        document.styles['Title'].font.bold=True
        document.styles['Title'].font.color.rgb=RGBColor.from_string('243746')
        document.styles['Normal'].font.size=Pt(11)
        document.styles['Normal'].paragraph_format.line_spacing=1.1
        document.styles['Title'].paragraph_format.space_before=Pt(0)
        document.styles['Title'].paragraph_format.space_after=Pt(4)
        document.styles['Title'].paragraph_format.keep_with_next=True
    for border in document.styles["Title"].element.xpath("./w:pPr/w:pBdr"):
        border.getparent().remove(border)
    document.styles["Heading 1"].font.size = Pt(11)
    document.styles["Heading 1"].font.bold = True
    document.styles["Heading 1"].paragraph_format.space_before = Pt(8)
    document.styles["Heading 1"].paragraph_format.keep_with_next = True
    document.add_paragraph(profile.name, "Title")
    contact = "  |  ".join(v for v in (profile.location, profile.phone, profile.email) if v)
    contact_line=document.add_paragraph(contact);contact_line.paragraph_format.space_after=Pt(2)
    for run in contact_line.runs:run.font.size=Pt(9.5)
    if profile.linkedin or profile.github:
        links=document.add_paragraph()
        if profile.linkedin:add_profile_hyperlink(links,profile.linkedin,label=profile.linkedin)
        if profile.linkedin and profile.github:links.add_run('  |  ').font.size=Pt(9.5)
        if profile.github:add_profile_hyperlink(links,profile.github)
        links.paragraph_format.space_after=Pt(12 if business_letter else 7)
    document.core_properties.author = profile.name
    document.core_properties.comments = ""
    return document


def save_atomic(document, path):
    temporary = path.with_name(uuid4().hex[:16] + ".tmp.docx")
    try:
        document.save(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def fallback_resume(profile, draft):
    resume = base_document(profile)
    resume.core_properties.title = profile.name + " Resume"
    resume.add_heading("Professional Summary", 1)
    resume.add_paragraph(draft.summary.text)
    resume.add_heading("Skills", 1)
    resume.add_paragraph("; ".join(c.text for c in draft.skills))
    if draft.experience:
        resume.add_heading("Professional Experience", 1)
        roles = {r.employer.casefold(): r for r in profile.roles}
        for experience in draft.experience:
            role = roles[experience.employer.casefold()]
            header = resume.add_paragraph()
            header.paragraph_format.keep_with_next = True
            header.add_run(role.title + " | " + role.employer).bold = True
            details = resume.add_paragraph(" | ".join(v for v in (role.location, role.dates) if v))
            details.paragraph_format.keep_with_next = True
            for claim in experience.bullets:
                paragraph = resume.add_paragraph(claim.text, "List Bullet")
                paragraph.paragraph_format.keep_together = True
    if draft.projects:
        resume.add_heading("Selected Personal Projects", 1)
        for project in draft.projects:
            paragraph = resume.add_paragraph(project.name)
            paragraph.runs[0].bold = True
            paragraph.paragraph_format.keep_with_next = True
            for claim in project.bullets:
                resume.add_paragraph(claim.text, "List Bullet")
    if profile.education:
        resume.add_heading("Education", 1)
        for education in profile.education:
            resume.add_paragraph(" | ".join(v for v in (education.degree, education.school, education.year) if v))
    return resume


def create_documents(folder: Path, profile, job, draft, *, template_path=None, template_sha256=None,
                     resume_source=None, resume_sha256=None):
    folder.mkdir(parents=True, exist_ok=True)
    letter = base_document(profile, business_letter=True)
    letter.core_properties.title = profile.name + " Cover Letter"
    date_line=letter.add_paragraph(datetime.now().astimezone().strftime('%B %d, %Y').replace(' 0',' '))
    date_line.paragraph_format.space_before=Pt(8)
    date_line.paragraph_format.space_after=Pt(6)
    for run in date_line.runs:run.font.size=Pt(10)
    subject=letter.add_paragraph(job.title + " | " + job.company)
    subject.paragraph_format.space_after=Pt(12)
    for run in subject.runs:
        run.bold=False;run.font.size=Pt(10.5);run.font.color.rgb=RGBColor.from_string('243746')
    greeting=letter.add_paragraph("Dear Hiring Manager,");greeting.paragraph_format.space_after=Pt(8)
    for claim in draft.letter:
        paragraph = letter.add_paragraph(claim.text)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
        paragraph.paragraph_format.space_after = Pt(9)
        paragraph.paragraph_format.keep_together = True
    signoff=letter.add_paragraph("Sincerely,");signoff.paragraph_format.space_after=Pt(2)
    signature=letter.add_paragraph(profile.name);signature.runs[0].bold=True
    paths = {kind: folder / document_filename(folder, job.company, job.title, kind) for kind in DOCUMENT_PREFIX}
    if resume_source:
        # Reuse validated bytes; never invoke either resume builder in this mode.
        if not resume_sha256 or hashlib.sha256(Path(resume_source).read_bytes()).hexdigest()!=resume_sha256:
            raise ValueError('Retained resume changed after validation.')
        os.link(resume_source,paths['resume'])
    elif template_path:
        save_reference_resume(paths["resume"], template_path, template_sha256, profile, draft)
    else:
        save_atomic(fallback_resume(profile, draft), paths["resume"])
    save_atomic(letter, paths["cover_letter"])
    return paths


DISCOVERY_COLUMNS = ["Unique Job ID", "Company", "Job Title", "Location", "Work Arrangement", "Employment Type",
    "Job Source", "Job Posting URL", "Employer Application URL", "Verified Posted Date", "First Discovered UTC",
    "Last Seen UTC", "Search Batch ID", "Qualification Tier", "Career Alignment", "Qualification / Review Reason",
    "Application Pipeline Status"]
APPLICATION_COLUMNS = ["Unique Application ID", "Linked Job ID", "Company", "Job Title", "Location", "Job Posting URL",
    "Original Discovery Source", "Application Destination / ATS", "Application Date UTC", "Submission Confirmation Type",
    "Submission Reference / Receipt", "Current Application Status", "Latest Employer Response", "Last Status Update UTC",
    "Next Action / Follow-Up", "Resume File Link", "Cover Letter File Link", "Application Folder Link", "Notes"]


def export_excel(workspace, db, applicant_id):
    with _EXCEL_LOCK:
        return _export_excel(workspace, db, applicant_id)


def _export_excel(workspace, db, applicant_id):
    """Rebuild the two views from SQLite; confirmed submissions alone enter Applications."""
    from datetime import timezone
    from openpyxl.styles import Alignment
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.utils import get_column_letter
    jobs, submitted, documents = db.tracker_data(applicant_id)
    workbook = Workbook()
    discovered = workbook.active; discovered.title = "Discovered Jobs"
    applications = workbook.create_sheet("Applications")
    discovered.append(DISCOVERY_COLUMNS); applications.append(APPLICATION_COLUMNS)

    def safe(value):
        return "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value

    def date(value):
        if not value:
            return None
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return instant.astimezone(timezone.utc).replace(tzinfo=None) if instant.tzinfo else instant

    def link(sheet, row, column, target):
        if target:
            cell=sheet.cell(row,column);cell.hyperlink=target;cell.style="Hyperlink"

    ranked = []
    for row in jobs:
        payload=json.loads(row['payload_json']); qualification=json.loads(row['qualification_json'] or '{}')
        ranked.append((row,payload,qualification))
    tiers={'Confident':0,'Target':1,'Reach':2,'Super Reach':3,'Needs Review':4,'Rejected':5}
    ranked.sort(key=lambda item:(tiers.get(item[2].get('outcome'),5), -datetime.fromisoformat(item[0]['created_at']).timestamp(),item[0]['job_id']))
    for row,job,qualification in ranked:
        pipeline=row['application_status'] or ("Documents: "+row['preparation_status'] if row['preparation_status'] else "Not prepared")
        reason='; '.join(qualification.get('reasons',[])[:2])
        if qualification.get('unknown_skills'):
            reason+='; Unverified technologies: '+', '.join(qualification['unknown_skills'])
        values=[row['job_id'],job['company'],job['title'],job.get('location',''),job.get('workplace','Unknown'),
            job.get('employment_type','Unknown'),row['sources'] or job['source'],job['job_url'],job.get('employer_url') or (job['apply_url'] if job['source'] in {'ashby','greenhouse','lever'} else ''),
            date(job.get('original_posted_at')) if job.get('original_posting_evidence') else None,
            date(row['first_discovered']),date(row['last_seen'] or job.get('fetched_at')),row['batch_id'],qualification.get('outcome','Not assessed'),
            qualification.get('career_status','Needs Review'),reason,pipeline]
        discovered.append([safe(v) for v in values])
        for column in (8,9):link(discovered,discovered.max_row,column,values[column-1])
    for row in submitted:
        job=json.loads(row['payload_json'] or '{}');run=row['document_run_id']
        resume=documents.get((run,'resume'),'');letter=documents.get((run,'cover_letter'),'')
        folder=workspace.path(resume).parent if resume else workspace.path('applications',applicant_id,row['application_id'])
        readable={}
        if run and resume:
            pinned={kind:workspace.path(path) for (rid,kind),path in documents.items() if rid==run}
            try:
                readable=application_view(workspace,db.profile(applicant_id),row['application_id'],run,row['company'],row['title'],pinned)
                folder=next(iter(readable.values())).parent
            except (OSError,ValueError):
                # Keep original submitted-document references even if an access view is locked/edited.
                row['notes']+=' Readable view unavailable; canonical submitted-document links retained.'
        values=[row['application_id'],row['job_id'],row['company'],row['title'],job.get('location',''),job.get('job_url') or row['url'],
            job.get('source','Manual'),row['destination'],date(row['submitted_at']),row['confirmation_type'],row['confirmation_reference'],
            row['status'],row['latest_response'],date(row['updated_at']),row['next_action'],
            str(readable.get('resume',workspace.path(resume))) if resume else '',str(readable.get('cover_letter',workspace.path(letter))) if letter else '',str(folder),row['notes']]
        applications.append([safe(v) for v in values])
        link(applications,applications.max_row,6,values[5])
        for column in (16,17,18):
            if values[column-1]:link(applications,applications.max_row,column,Path(values[column-1]).as_uri())
    for sheet,widths,date_columns,status_column in [
        (discovered,[39,26,55,28,20,20,23,45,45,22,25,25,39,22,22,75,34],(10,11,12),14),
        (applications,[39,39,26,55,28,45,24,36,25,35,55,31,65,25,55,45,45,45,65],(9,14),12)]:
        sheet.sheet_view.showGridLines=False;sheet.freeze_panes='D2';sheet.row_dimensions[1].height=34
        for cell in sheet[1]:
            cell.font=Font(name='Calibri',size=11,bold=True,color='FFFFFF');cell.fill=PatternFill('solid',fgColor='243746')
            cell.alignment=Alignment(vertical='center',wrap_text=True)
        for column,width in enumerate(widths,1):sheet.column_dimensions[get_column_letter(column)].width=width
        for cells in sheet.iter_rows(min_row=2):
            import math
            # Conservative wrapping allowance; full assessments stay in SQLite.
            lines=max(math.ceil(len(str(cell.value or ''))/max(12,widths[cell.column-1]-10)) for cell in cells)
            sheet.row_dimensions[cells[0].row].height=max(45,min(180,lines*15+8))
            for cell in cells:cell.alignment=Alignment(vertical='top',wrap_text=True)
            for column in date_columns:cells[column-1].number_format='mm/dd/yyyy hh:mm'
        if sheet.max_row>1:
            table=Table(displayName='DiscoveredJobs' if sheet is discovered else 'SubmittedApplications',ref=sheet.dimensions)
            table.tableStyleInfo=TableStyleInfo(name='TableStyleMedium2',showRowStripes=True);sheet.add_table(table)
        else:
            # Native Excel rejects a header-only table. Do not fabricate a
            # blank submission row: add the table when a confirmed record exists.
            sheet.auto_filter.ref=sheet.dimensions
        status_letter=get_column_letter(status_column)
        if sheet.max_row>1:
            for text,color in [('Rejected','FCE4D6'),('Needs Review','FFF2CC'),('Confident','E2F0D9'),('Offer Received','E2F0D9'),('Interview Requested','DDEBF7')]:
                sheet.conditional_formatting.add(f'{status_letter}2:{status_letter}{sheet.max_row}',
                    CellIsRule(operator='equal',formula=['"'+text+'"'],fill=PatternFill('solid',fgColor=color)))
    destination=workspace.path('exports',applicant_id+'.xlsx');destination.parent.mkdir(parents=True,exist_ok=True)
    temporary=destination.with_name(destination.stem+'.'+uuid4().hex+'.tmp.xlsx')
    try:
        workbook.save(temporary);os.replace(temporary,destination)
    finally:
        workbook.close();temporary.unlink(missing_ok=True)
    db.record_export(applicant_id,str(destination.relative_to(workspace.root)),applications=[r['application_id'] for r in submitted])
    return destination
