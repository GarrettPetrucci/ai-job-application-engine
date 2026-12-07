"""Feasibility results for the injected local fixture inspector."""
from datetime import datetime, timezone

FEASIBILITY_VERSION = 'synthetic-form-v1'

def failure(reason, category, **evidence):
    return {'usable': False, 'reason': reason, 'category': category, **evidence}

def check(job):
    return failure('No offline form inspector was supplied.', 'Unsupported Application')
