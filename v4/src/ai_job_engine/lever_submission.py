"""Not part of the public release: Lever submission code. Only the URL recognition used by receipt matching is kept."""
import re
from urllib.parse import urlsplit

def posting(url, *, local=False):
    p=urlsplit(url)
    if p.query or p.fragment or p.username or p.password:return None
    if local:
        if p.scheme!='http' or p.hostname not in {'127.0.0.1','localhost'}:return None
    elif p.scheme!='https' or p.netloc not in {'jobs.lever.co','jobs.eu.lever.co'}:return None
    match=re.fullmatch(r'/([\w-]+)/([a-f0-9-]{36})/apply',p.path)
    if not match:return None
    from uuid import UUID
    try:identifier=str(UUID(match[2]))
    except ValueError:return None
    if identifier!=match[2]:return None
    return {'board':match[1],'requisition':identifier,'post_url':url,
            'confirmation_url':url.removesuffix('/apply')+'/thanks'}
