"""Wire protocol constants and JSON envelope helpers.

Python 3.7 compatible, standard library only.
Every HTTP response uses the same envelope:

    success: {"ok": true,  "data": <payload>, "error": null}
    failure: {"ok": false, "data": null, "error": {"code": "...", "message": "..."}}
"""

SERVICE_NAME = 's4bridge'
VERSION = '0.1.0'
API_VERSION = 1


class ErrorCode(object):
    BAD_REQUEST = 'bad_request'
    NOT_FOUND = 'not_found'
    METHOD_NOT_ALLOWED = 'method_not_allowed'
    UNAUTHORIZED = 'unauthorized'
    PAYLOAD_TOO_LARGE = 'payload_too_large'
    GAME_NOT_READY = 'game_not_ready'
    SIM_NOT_FOUND = 'sim_not_found'
    SIM_NOT_INSTANCED = 'sim_not_instanced'
    AFFORDANCE_NOT_FOUND = 'affordance_not_found'
    TARGET_NOT_FOUND = 'target_not_found'
    INTERACT_FAILED = 'interact_failed'
    INTERACTION_NOT_FOUND = 'interaction_not_found'
    TIMEOUT = 'timeout'
    QUEUE_FULL = 'queue_full'
    UNAVAILABLE = 'unavailable'
    CHEAT_FAILED = 'cheat_failed'
    NOTIFY_FAILED = 'notify_failed'
    DIALOG_NOT_FOUND = 'dialog_not_found'
    DIALOG_RESPOND_FAILED = 'dialog_respond_failed'
    DIALOGS_UNAVAILABLE = 'dialogs_unavailable'
    INTERNAL_ERROR = 'internal_error'


def ok(data):
    """Wrap a payload in the success envelope."""
    return {'ok': True, 'data': data, 'error': None}


def error(code, message, details=None):
    """Wrap an error in the failure envelope."""
    err = {'code': code, 'message': message}
    if details is not None:
        err['details'] = details
    return {'ok': False, 'data': None, 'error': err}
