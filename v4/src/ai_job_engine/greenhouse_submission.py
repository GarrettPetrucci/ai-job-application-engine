"""Not part of the public release: Greenhouse submission contracts. Only the URL recognition used by receipt matching is kept."""
import re
from urllib.parse import urlsplit

def route_posting(url,*,local=False):
    p=urlsplit(url)
    if p.username or p.password or (p.query and not local) or p.fragment:return None
    if local:
        if p.scheme!='http' or p.hostname not in {'127.0.0.1','localhost'}:return None
    elif p.scheme!='https' or p.netloc!='job-boards.greenhouse.io':return None
    match=re.fullmatch(r'/([a-zA-Z0-9_-]+)/jobs/([0-9]+)',p.path)
    if not match:return None
    base=p.scheme+'://'+p.netloc
    return {'board':match[1],'requisition':match[2],'entry':base+p.path,
            'post':base+p.path if local else 'https://boards.greenhouse.io'+p.path,
            'confirmation':base+p.path+'/confirmation'}


def supported_posting(url,company,title,*,local=False):
    """Bind a strict hosted route to the stored verified job, then validate the
    live public form/endpoint/identity in contract_for. URL shape grants no permit.
    Custom embeds, employer redirects and unknown serialization remain unsupported.
    """
    route=route_posting(url,local=local)
    if not route or not company or not title:return None
    return {**route,'company':company,'title':title,'city_required':False}


def reviewed_contract(entry_url, contract):
    return False
