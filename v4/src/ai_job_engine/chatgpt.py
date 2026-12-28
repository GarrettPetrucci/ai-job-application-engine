"""Not part of the public release: the model account connector. No network access, no credential storage."""


class ChatGPTError(ValueError):
    pass


class ChatGPTUnavailable(ChatGPTError):
    pass


class CredentialStorageError(ChatGPTError):
    pass


class CredentialDecryptionError(CredentialStorageError):
    pass


def dpapi(data, *, decrypt=False):
    raise CredentialStorageError('Not part of the public release: credential encryption.')


class ChatGPTClient:
    def __init__(self, *args, **kwargs):
        raise ChatGPTUnavailable('Not part of the public release: the model account connector.')
