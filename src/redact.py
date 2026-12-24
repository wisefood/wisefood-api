"""Keep credentials out of the logs (GW-16).

uvicorn's access log, and the gateway's own error lines, record the request
path. Some paths and query strings carry the only credential for something:
a share link's token is the whole of its protection, a reminder's unsubscribe
token acts for the account, and a signed image-preview link carries its
signature. Those are shortened to a recognisable prefix wherever a path is
logged.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qsl, urlencode

#: Path segments that follow these prefixes are credentials.
_PATH_TOKEN = re.compile(r"(/api/v1/shares/(?:public/)?)([^/?#]+)")
#: Query parameters that are credentials.
_SECRET_PARAMS = {"token", "sig", "access_token", "refresh_token", "code", "password", "client_secret"}
_KEEP = 6


def _short(value: str) -> str:
    return value[:_KEEP] + "…" if len(value) > _KEEP else "…"


def redact_path(path: str) -> str:
    """`path` (optionally with a query string) with its credentials shortened."""
    if not path:
        return path
    base, sep, query = path.partition("?")
    base = _PATH_TOKEN.sub(lambda m: m.group(1) + _short(m.group(2)), base)
    if sep and query:
        try:
            pairs = parse_qsl(query, keep_blank_values=True)
        except Exception:
            return base + "?…"
        if any(name.lower() in _SECRET_PARAMS for name, _ in pairs):
            query = urlencode(
                [(name, _short(value) if name.lower() in _SECRET_PARAMS else value)
                 for name, value in pairs],
                safe="…:/",
            )
    return base + (sep + query if sep else "")


class AccessLogRedactor(logging.Filter):
    """Rewrites the path in uvicorn's access-log records.

    uvicorn logs `'%s - "%s %s HTTP/%s" %d'` with args (client, method, path,
    http_version, status); only the path is touched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
                record.args = args[:2] + (redact_path(args[2]),) + args[3:]
        except Exception:
            pass
        return True
