"""Not part of the public release: the Gmail OAuth connector. Receipt matching is tested with in-memory messages."""


class GmailError(ValueError):
    """Only fixed, non-sensitive messages may leave the integration."""


def libraries():
    raise GmailError('Not part of the public release: the Gmail connector.')


class GmailClient:
    def __init__(self, *args, **kwargs):
        pass

    def status(self):
        return {'available': False, 'connected': False, 'message': 'Gmail is not part of the public demo.'}

    def messages(self, *args, **kwargs):
        raise GmailError('Not part of the public release: the Gmail connector.')
