"""Terminal URI matching helpers.

Pure module, no GTK/Vte imports, so link-shape behavior is testable headlessly.
"""

import os
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


# RFC 3986 scheme followed by // and a non-whitespace path. Keeping the //
# requirement avoids treating ordinary text like "Note: this" as a link.
URI_SCHEME_PATTERN = r'\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+'

_URI_SCHEME_RE = re.compile(r'^([a-zA-Z][a-zA-Z0-9+.-]*)://')


def uri_scheme(uri: str) -> str | None:
    """Return the lowercase scheme for a // URI, or None."""
    match = _URI_SCHEME_RE.match(uri)
    return match.group(1).lower() if match else None


def normalize_launch_uri(uri: str) -> str:
    """Return a file URI Gio can open.

    ``file://~/.foo`` is a URI with host ``~`` and path ``/.foo``. Gio's
    path is None, so Open URL and Ctrl-click do nothing. Expand a leading
    tilde (as the host, or as ``/~`` in the path) to the local home
    directory and emit ``file:///abs/path``. Other schemes, and file URIs
    that do not use a tilde, are unchanged.
    """
    if not isinstance(uri, str) or not uri or uri_scheme(uri) != 'file':
        return uri
    parts = urlsplit(uri)
    host = parts.netloc
    path = unquote(parts.path or '')
    if host.startswith('~'):
        path = host + path
    elif path.startswith('/~'):
        path = path[1:]
    else:
        return uri
    if not path.startswith('~'):
        return uri
    expanded = os.path.expanduser(path)
    if not expanded.startswith('/'):
        return uri
    return Path(expanded).as_uri()
