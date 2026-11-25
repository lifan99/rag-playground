"""Wire contracts shared by job execution, HTTP receipts, and snapshot inspection."""
from uuid import UUID


LEXICAL_MODES = ('tf', 'legacy_unique', 'tf_technical')


def valid_rebuild_payload(payload):
    if (not isinstance(payload, dict) or set(payload) != {'version', 'operation', 'document_ids', 'lexical'}
            or payload['operation'] != 'rebuild' or type(payload['version']) is not int):
        return False
    version = payload['version']
    if version not in (1, 2):
        return False
    modes = LEXICAL_MODES if version == 1 else (*LEXICAL_MODES, 'active')
    if payload['lexical'] not in modes:
        return False
    ids = payload['document_ids']
    if ids is None:
        return True
    if not isinstance(ids, list) or not ids:
        return False
    try:
        return all(isinstance(value, str) and str(UUID(value)) == value for value in ids)
    except ValueError:
        return False


def matches_http_job(payload, origin, max_attempts, document=None):
    if (origin != 'http' or type(max_attempts) is not int or max_attempts != 3
            or not valid_rebuild_payload(payload)):
        return False
    ids = payload['document_ids']
    return (ids is not None and len(ids) == 1 and (document is None or ids == [document])
            and (payload['version'], payload['lexical']) in ((1, 'tf'), (2, 'active')))
