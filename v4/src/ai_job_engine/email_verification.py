"""Message body text for receipt matching. Not part of the public release: verification-code handling."""
import base64
from html.parser import HTMLParser

from .gmail import GmailError


class Text(HTMLParser):
    def __init__(self):super().__init__();self.parts=[];self.hidden=0
    def handle_starttag(self,tag,attrs):
        if tag in {'script','style'}:self.hidden+=1
        self.parts.append('\n')
    def handle_endtag(self,tag):
        if tag in {'script','style'}:self.hidden=max(0,self.hidden-1)
        self.parts.append('\n')
    def handle_data(self,data):
        if not self.hidden:self.parts.append(data)


class _LinkedText(Text):
    """Expose visible anchor labels to callers that inspect receipt templates."""
    boundaries = {'address', 'article', 'blockquote', 'br', 'div', 'footer', 'h1', 'h2', 'h3', 'hr',
                  'li', 'p', 'section', 'script', 'style', 'table', 'td', 'tr'}

    def __init__(self, links):
        super().__init__()
        self.links = links
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        if tag in self.boundaries:
            super().handle_starttag(tag, attrs)
        if tag == 'a' and not self.hidden and len(self.links) < 30:
            self.anchor = dict(attrs).get('href'), len(self.parts)

    def handle_endtag(self, tag):
        if tag == 'a' and self.anchor is not None:
            href, start = self.anchor
            if href and len(self.links) < 30:
                self.links.append((' '.join(''.join(self.parts[start:]).split()), href))
            self.anchor = None
        if tag in self.boundaries:
            super().handle_endtag(tag)


def content(payload, *, links=None):
    if payload.get('filename'):return ''
    if payload.get('mimeType') in {'text/plain','text/html'}:
        raw=payload.get('body',{}).get('data','')
        if len(raw)>131072:raise GmailError('Verification message exceeds the supported size. Needs Attention.')
        try:text=base64.urlsafe_b64decode(raw+'='*((-len(raw))%4)).decode('utf8')
        except Exception:raise GmailError('Verification message format needs review.') from None
        if payload['mimeType']=='text/html':
            parser = Text() if links is None else _LinkedText(links)
            parser.feed(text)
            text = ''.join(parser.parts)
        return text
    return '\n'.join(content(p, links=links) for p in payload.get('parts',[])[:20])


class EmailChallenge:
    def __init__(self, *args, **kwargs):
        raise GmailError('Not part of the public release: verification-code handling.')


class EmailVerificationMonitor(EmailChallenge):
    pass
