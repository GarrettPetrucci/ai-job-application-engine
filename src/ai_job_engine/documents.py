"""V3 Word builders using original programmatic formatting."""
from datetime import datetime
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor


DOCUMENT_PREFIX = {'resume': 'Resume', 'cover_letter': 'Cover_Letter'}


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


def create_documents(folder: Path, profile, job, draft):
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
    save_atomic(fallback_resume(profile, draft), paths["resume"])
    save_atomic(letter, paths["cover_letter"])
    return paths
