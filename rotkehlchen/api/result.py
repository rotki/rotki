import json
import logging
import traceback
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final

from flask import Response, make_response

from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.serialization.serialize import process_result

if TYPE_CHECKING:
    from rotkehlchen.errors.misc import RequestFieldRemoteError


@dataclass(frozen=True, slots=True)
class OkResult:
    """A request that succeeded.

    `message` carries a note for a success the user should still read, such as a restored
    backup. `status` is 200 unless the success needs another code, such as the 202 of a
    bank connection that waits for a second factor.
    """
    result: Any
    message: str = ''
    status: HTTPStatus = HTTPStatus.OK


@dataclass(frozen=True, slots=True)
class FailResult:
    """A request that failed, with the cause that says whether retrying can help.

    `result` is set only for the few failures that hand data back with the error, such as
    the report an accounting error belongs to.
    """
    message: str
    status: HTTPStatus
    cause: FailureCause
    result: Any = None


type ApiResult = OkResult | FailResult


def serialize_result(result: ApiResult) -> dict[str, Any]:
    """The wire form of a result. Only a failure carries a cause."""
    serialized: dict[str, Any] = {'result': result.result, 'message': result.message}
    if isinstance(result, FailResult):
        serialized['cause'] = result.cause
    return process_result(serialized)


def api_response(result: ApiResult, log_result: bool = True) -> Response:
    return make_response(
        (
            json.dumps(serialize_result(result)),
            result.status,
            {
                'mimetype': 'application/json',
                'Content-Type': 'application/json',
                'rotki-log-result': log_result,  # popped by after request callback
            }),
    )


def redacted_internal_error(error: BaseException) -> FailResult:
    """Keep the stack for debugging private requests without printing the exception payload."""
    logging.getLogger(__name__).error(
        'Private API request failed with %s. Traceback:\n%s',
        type(error).__name__,
        ''.join(traceback.format_tb(error.__traceback__)),
    )
    return FailResult(
        'Request failed unexpectedly. See the backend log for details.',
        HTTPStatus.INTERNAL_SERVER_ERROR,
        FailureCause.INTERNAL,
    )


def request_field_failure(error: RequestFieldRemoteError) -> FailResult:
    """Answers like a validation error for that field, but with the remote's cause"""
    return FailResult(
        json.dumps({error.field_name: [str(error)]}),
        HTTPStatus.BAD_REQUEST,
        error.cause,
    )


AUTH_REQUIRED: Final = FailResult(
    'Authentication required',
    HTTPStatus.UNAUTHORIZED,
    FailureCause.AUTH,
)
NOT_LOGGED_IN: Final = FailResult(  # a session state, not rejected credentials
    'No user is currently logged in',
    HTTPStatus.UNAUTHORIZED,
    FailureCause.CONFLICT,
)
