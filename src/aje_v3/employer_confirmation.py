"""Posting identity for fixture receipt matching."""
from pathlib import Path
import struct
from .job_search import official_identity

def confirmation_routes(url, company, title):
    identity = official_identity(url)
    if identity and identity[0] in {'greenhouse','lever'}:
        return identity[0], identity[2]

def record_confirmation(*args, **kwargs):
    raise ValueError("Use the fixture acknowledgment mailbox.")

def _png(path):
    if isinstance(path, bytes):
        image = path
    else:
        with Path(path).open('rb') as stream:
            image = stream.read(12_000_001)
    if (len(image) > 12_000_000 or len(image) < 45 or not image.startswith(b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR')
        or not image.endswith(b'\0\0\0\0IEND\xaeB`\x82')):
        raise ValueError('Choose a PNG screenshot under 12 MB.')
    width, height = struct.unpack('>II', image[16:24])
    if not width or not height or width * height > 24_000_000:
        raise ValueError('Choose a screenshot with at most 24 million pixels.')
    return image
