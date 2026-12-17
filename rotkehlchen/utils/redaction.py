"""Leaf module, so that low level code which logging itself imports can use it"""
from typing import Final
from urllib.parse import urlsplit

REDACTED_VALUE: Final = '[REDACTED]'


def redact_url(url: str, text: str | None = None) -> str:
    """Return the text, by default the url itself, with every part of the url that can
    carry credentials replaced: the user info, the path and the query. The host is kept.

    Pass the text of an error to redact what it repeats of the url that was requested.
    """
    if text is None:
        text = url

    try:
        parts = urlsplit(url if '://' in url else f'//{url}')
    except ValueError:  # not a valid url, so there is no telling where a secret could be
        return text.replace(url, REDACTED_VALUE)

    if parts.query != '':
        text = text.replace(parts.query, REDACTED_VALUE)
    if '@' in parts.netloc:
        text = text.replace(f'{parts.netloc.rpartition("@")[0]}@', f'{REDACTED_VALUE}@')
    if (path := parts.path.rstrip('/')) != '':
        text = text.replace(path, f'/{REDACTED_VALUE}')

    return text
