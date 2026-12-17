import logging.config
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from rotkehlchen.utils.misc import is_production, timestamp_to_date, ts_now
from rotkehlchen.utils.redaction import REDACTED_VALUE, redact_url

PYWSGI_RE = re.compile(r'\[(.*)\] ')

TRACE = logging.DEBUG - 5

# Keys whose values are secrets in API request bodies and responses: user passwords,
# premium credentials, exchange keys, external service keys, bank logins and OAuth tokens.
SENSITIVE_KEYS: Final = frozenset((
    'password',
    'new_password',
    'old_password',
    'current_password',
    'premium_api_key',
    'premium_api_secret',
    'api_key',
    'api_secret',
    'passphrase',
    'kraken_futures_api_key',
    'kraken_futures_api_secret',
    'access_token',
    'refresh_token',
    'credentials',
    'pin',
    'secret',
    'token',
    'username',
))
# Keys whose values are node urls. Providers put the credentials in the url itself.
URL_KEYS: Final = frozenset((
    'endpoint',
    'ksm_rpc_endpoint',
    'dot_rpc_endpoint',
    'beacon_rpc_endpoint',
    'btc_mempool_api',
))
ALL_REDACTED_KEYS: Final = SENSITIVE_KEYS | URL_KEYS
# Fast raw-JSON pre-check for API response debug logging: matches any redacted key name
# followed by a JSON colon. When absent from the serialized response bytes, the response
# cannot contain a sensitive or URL key at any depth and can be logged directly without
# parsing JSON, traversing containers, or repr()-formatting the payload.
REDACTED_JSON_KEY_RE: Final = re.compile(
    b'"(?:' + b'|'.join(re.escape(key.encode()) for key in sorted(ALL_REDACTED_KEYS)) + b')"\\s*:',
    re.IGNORECASE,
)


def redact_sensitive(data: Any) -> Any:
    """Return data with the value of every key in SENSITIVE_KEYS replaced, and the
    credentials in the value of every key in URL_KEYS, at any depth and in any case.
    The input is not modified."""
    if isinstance(data, dict):
        redacted: dict[Any, Any] | None = None
        for key, value in data.items():
            name = key.lower() if isinstance(key, str) else None
            if name in SENSITIVE_KEYS:
                new_value: Any = REDACTED_VALUE
            elif name in URL_KEYS and isinstance(value, str):
                new_value = redact_url(value)
            elif isinstance(value, dict | list | tuple):
                new_value = redact_sensitive(value)
            else:
                new_value = value

            if redacted is not None:
                redacted[key] = new_value
            elif new_value is not value:
                redacted = dict(data)
                redacted[key] = new_value

        return data if redacted is None else redacted

    if isinstance(data, list | tuple):
        redacted_items: list[Any] | None = None
        for idx, item in enumerate(data):
            new_item = redact_sensitive(item) if isinstance(item, dict | list | tuple) else item
            if redacted_items is not None:
                redacted_items.append(new_item)
            elif new_item is not item:
                redacted_items = list(data[:idx])
                redacted_items.append(new_item)

        if redacted_items is None:
            return data
        return type(data)(redacted_items)

    return data


def add_logging_level(
        level_name: str,
        level_num: int,
        method_name: str | None = None,
) -> None:
    """
    Comprehensively adds a new logging level to the `logging` module and the
    currently configured logging class.

    `level_name` becomes an attribute of the `logging` module with the value
    `level_num`. `method_name` becomes a convenience method for both `logging`
    itself and the class returned by `logging.getLoggerClass()` (usually just
    `logging.Logger`). If `method_name` is not specified, `level_name.lower()` is
    used.

    To avoid accidental clobberings of existing attributes, this method will
    raise an `AttributeError` if the level name is already an attribute of the
    `logging` module or if the method name is already present

    Example
    -------
    >>> add_logging_level('TRACE', logging.DEBUG - 5)
    >>> logging.getLogger(__name__).setLevel("TRACE")
    >>> logging.getLogger(__name__).trace('that worked')
    >>> logging.trace('so did this')
    >>> logging.TRACE
    5

    taken from: https://stackoverflow.com/a/35804945/110395
    """
    if not method_name:
        method_name = level_name.lower()

    if hasattr(logging, level_name):
        raise AttributeError(f'{level_name} already defined in logging module')
    if hasattr(logging, method_name):
        raise AttributeError(f'{method_name} already defined in logging module')
    if hasattr(logging.getLoggerClass(), method_name):
        raise AttributeError(f'{method_name} already defined in logger class')

    # This method was inspired by the answers to Stack Overflow post
    # http://stackoverflow.com/q/2183233/2988730, especially
    # http://stackoverflow.com/a/13638084/2988730
    def log_for_level(self: logging.Logger, message: str, *args: Any, **kwargs: Any) -> None:
        if self.isEnabledFor(level_num):
            self._log(level_num, message, args, **kwargs)  # pylint:disable=protected-access

    def log_to_root(message: str, *args: Any, **kwargs: Any) -> None:
        logging.log(level_num, message, *args, **kwargs)  # noqa: LOG015  # this logs to root on purpose

    logging.addLevelName(level_num, level_name)
    setattr(logging, level_name, level_num)
    setattr(logging.getLoggerClass(), method_name, log_for_level)
    setattr(logging, method_name, log_to_root)


if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, MutableMapping
    class RotkehlchenLogger(logging.Logger):
        """Just for typing. Have not found another way to do correct type checking
        for custom log level loggers"""

        def trace(self, msg: str, *args: Any, **kwargs: Any) -> None:  # pylint: disable=unused-argument
            ...


class RotkehlchenLogsAdapter(logging.LoggerAdapter):

    def __init__(self, logger: logging.Logger):
        super().__init__(logger, extra={})

    def process(self, given_msg: Any, kwargs: MutableMapping[str, Any]) -> tuple[str, dict]:
        """
        This is the main post-processing function for rotki logs

        This function:
        - appends all kwargs to the final message, redacting any sensitive information
        - prepends the current task's thread name to the log message
        """
        msg = str(given_msg)
        sanitized_kwargs = redact_sensitive(dict(kwargs))
        msg = threading.current_thread().name + ': ' + msg + ','.join(f' {k}={v}' for k, v in sanitized_kwargs.items())  # noqa: E501
        return msg, {}

    def trace(self, msg: str, *args: Any, **kwargs: Any) -> None:
        """
        Delegate a trace call to the underlying logger.
        """
        self.log(TRACE, msg, *args, **kwargs)


class PywsgiFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        """Filter out the additional timestamp put in by pywsgi

        This is really a hack to fix https://github.com/rotki/rotki/issues/1192

        It seems that the way they do the logging in pywsgi they create the log
        entry completely on their own. So the %message part of the entry contains
        everything and is hence not properly customizale via normal python logging.

        Other options apart from using this filter would be:
        - Ignore it and just have the timestamp two times in the logs
        - Completely disable pywsgi logging and perhaps move it all to the
        rest api.
        """
        record.msg = PYWSGI_RE.sub('', record.msg)
        return True


class StdoutFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        return datetime.fromtimestamp(record.created, tz=UTC).isoformat(
            timespec='microseconds',
        ).replace('+00:00', 'Z')


class SensitiveProtocolFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        """FinTS wire dumps contain login identifiers and must never reach a log handler."""
        return record.name != 'fints.connection'


def configure_logging(args: argparse.Namespace) -> None:
    loglevel = args.loglevel
    formatters = {
        'stdout': {
            '()': StdoutFormatter,
            'format': '%(asctime)s [core] %(levelname)s %(name)s %(message)s',
        },
        'default': {
            'format': '[%(asctime)s] %(levelname)s %(name)s %(message)s',
            'datefmt': '%d/%m/%Y %H:%M:%S %Z',
        },
    }
    handlers = {
        'console': {
            'class': 'logging.StreamHandler',
            'stream': 'ext://sys.stdout',
            'level': loglevel,
            'formatter': 'stdout',
            'filters': ['sensitive_protocol'],
        },
    }

    if args.max_logfiles_num < 0:
        backups_num = 0
    else:
        backups_num = args.max_logfiles_num - 1

    if args.logtarget == 'file':
        given_filepath = Path(args.logfile)
        filepath = given_filepath
        if not is_production():  # in develop mode. Append date to each file
            date = timestamp_to_date(
                ts=ts_now(),
                formatstr='%Y%m%d_%H%M%S',
                treat_as_local=True,
            )
            filepath = given_filepath.parent / f'{date}_{given_filepath.name}'

        selected_handlers = ['file']
        single_log_max_bytes = int(
            (args.max_size_in_mb_all_logs * 1024 * 1000) / args.max_logfiles_num,
        )
        handlers['file'] = {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': filepath,
            'mode': 'a',
            'maxBytes': single_log_max_bytes,
            'backupCount': backups_num,
            'level': loglevel,
            'formatter': 'default',
            'filters': ['sensitive_protocol'],
            'encoding': 'utf-8',
        }
    else:
        selected_handlers = ['console']

    filters = {
        'pywsgi': {
            '()': PywsgiFilter,
        },
        'sensitive_protocol': {
            '()': SensitiveProtocolFilter,
        },
    }
    loggers: dict[str, Any] = {
        '': {  # root logger
            'level': loglevel,
            'handlers': selected_handlers,
        },
        'rotkehlchen.api.server.pywsgi': {
            'level': loglevel,
            'handlers': selected_handlers,
            'filters': ['pywsgi'],
            'propagate': False,
        },
    }
    logging.config.dictConfig({
        'version': 1,
        'disable_existing_loggers': False,
        'filters': filters,
        'formatters': formatters,
        'handlers': handlers,
        'loggers': loggers,
    })

    if not args.logfromothermodules:
        logging.getLogger('urllib3').setLevel(logging.CRITICAL)
        logging.getLogger('httpx').setLevel(logging.CRITICAL)
        logging.getLogger('httpcore').setLevel(logging.CRITICAL)
        logging.getLogger('urllib3.connectionpool').setLevel(logging.CRITICAL)
        logging.getLogger('substrateinterface.base').setLevel(logging.CRITICAL)
        logging.getLogger('eth_hash').setLevel(logging.CRITICAL)
        logging.getLogger('vcr').setLevel(logging.CRITICAL)


log = RotkehlchenLogsAdapter(logging.getLogger(__name__))


def enter_exit_debug_log(name: str | None = None) -> Callable:
    """Decorator to debug log enter and exit events of a function"""
    def log_decorator(function: Callable) -> Callable:
        def log_wrapped(*args: tuple[Any, ...], **kwargs: dict[str, Any]) -> None:
            function_name = function.__name__ if name is None else name
            log.debug(f'Enter {function_name}')
            result = function(*args, **kwargs)
            log.debug(f'Exit {function_name}')
            return result
        return log_wrapped
    return log_decorator
