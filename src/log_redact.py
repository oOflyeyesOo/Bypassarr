"""Redaction helpers for everything Bypassarr writes to the logs.

The /v1 API accepts credentials by design: target-site cookies, proxy
username/password, ``postData`` bodies, header values and URLs that carry
signed query parameters.  None of that may reach a log line - log files get
shipped to shared filesystems, copied into bug reports and pasted into chat.

Everything here is pure standard library with no browser or network imports,
so the offline regression tests under ``tests/`` can exercise every helper
directly, without launching Chrome.

These helpers only touch *logs*.  The /v1 response payload is never modified,
so the FlareSolverr / Prowlarr contract is preserved: callers still receive
full cookies, response bodies and errors exactly as before.
"""

import re
from urllib.parse import urlparse, urlunparse

REDACTED = "***"

# Scalar dict keys whose value is replaced outright (tokens, API keys, ...).
# Cookies / proxy / postData / headers are handled explicitly instead, because
# those keep the useful, non-secret structure (names, host, form fields) around
# the secret so the log line stays diagnosable.
_MASK_KEY_RE = re.compile(
    r'(password|passwd|pwd|secret|token|api[_-]?key|authorization|credential|bearer)',
    re.I,
)

# Free-form text (error messages, stats entries) may embed a URL.
_URL_RE = re.compile(r'(?<![a-zA-Z0-9+.\-])[a-zA-Z][a-zA-Z0-9+.\-]*://[^\s"\'<>\\]+')

# `key=value` / `key:value` secrets that show up inline in error strings.
_KV_SECRET_RE = re.compile(
    r'\b(password|passwd|pwd|api[_-]?key|client[_-]?key|access[_-]?token|'
    r'refresh[_-]?token|client[_-]?secret|token|secret|authorization|cf_clearance|cookie|set-cookie)'
    r'(\s*[=:]\s*)(?:bearer\s+|basic\s+)?("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s&"\'<>]+)',
    re.I,
)

# Header lines in free-form text (Cookie/Set-Cookie/Authorization/...: value).
_HEADER_LINE_RE = re.compile(
    r'(?im)^(\s*(?:set-cookie|cookie|authorization|proxy-authorization|x-api-key)\s*:\s*)([^\r\n]+)$'
)

# JSON-quoted secret keys: "key": "value" (or other JSON value) inside arbitrary text.
_JSON_SECRET_KEY_RE = re.compile(
    r'(?i)("(?:[^"]*(?:password|passwd|pwd|secret|token|api[_-]?key|client[_-]?key|'
    r'authorization|credential|bearer|cookie|session)[^"]*)"\s*:\s*)'
    r'("(?:[^"\\]|\\.)*"|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?|true|false|null)',
    re.I,
)

# A form-encoded pair: a field name before the first '='.
_FORM_PAIR_RE = re.compile(r'^[\w%\-.+~\[\]]+=')


def _redact_query(query):
    """Keep parameter names, replace every value (and bare tokens) with ***."""
    if not query:
        return ''
    out = []
    for part in query.split('&'):
        if not part:
            continue
        if '=' not in part:
            # A bare query segment is almost always an opaque token.
            out.append(REDACTED)
            continue
        key, value = part.split('=', 1)
        if value == '' or part.endswith('='):
            # Empty value or base64-style trailing padding: the segment itself
            # is the secret (for example `YWJjZA==`), so drop the key too.
            out.append(REDACTED)
            continue
        out.append('%s=%s' % (key, REDACTED))
    return '&'.join(out)


def redact_url(url):
    """Strip credentials, query values and fragments from a URL.

    Keeps scheme, host, port and path so the line stays useful for debugging;
    userinfo becomes ``***@`` and the fragment is dropped.
    """
    if not isinstance(url, str) or not url:
        return url
    try:
        parts = urlparse(url)
    except Exception:
        return REDACTED

    netloc = parts.netloc
    if parts.username is not None or parts.password is not None:
        host = parts.hostname or ''
        try:
            port = parts.port
        except ValueError:
            port = None
        # Preserve IPv6 literal brackets when rebuilding netloc.
        if ':' in host and not host.startswith('['):
            host = '[%s]' % host
        if port is not None:
            host = '%s:%s' % (host, port)
        netloc = '%s@%s' % (REDACTED, host)

    try:
        query = _redact_query(parts.query)
        # Fragments are dropped: a common place for access tokens, and they
        # never help debugging.
        return urlunparse((parts.scheme, netloc, parts.path, parts.params, query, ''))
    except Exception:
        return REDACTED


def redact_post_data(post_data):
    """Mask the values of a form-encoded body, keeping the field names.

    Bodies that do not look like form data (JSON, base64, ...) are replaced
    entirely so no prefix of an opaque secret leaks.
    """
    if post_data is None:
        return None
    if not isinstance(post_data, str):
        post_data = str(post_data)
    body = post_data[1:] if post_data.startswith('?') else post_data
    if not body:
        return body
    segments = [s for s in body.split('&') if s]
    if not all(_FORM_PAIR_RE.match(s) and not s.endswith('=') for s in segments):
        return REDACTED
    return _redact_query(body) or REDACTED


def redact_cookies(cookies):
    """Keep cookie names/domains, replace cookie *values* with ***."""
    if isinstance(cookies, list):
        return [redact_cookies(c) for c in cookies]
    if isinstance(cookies, dict):
        out = {}
        for key, value in cookies.items():
            if isinstance(value, str) and (key == 'value' or _MASK_KEY_RE.search(key)):
                out[key] = REDACTED
            else:
                out[key] = value
        return out
    if isinstance(cookies, str):
        return REDACTED
    return cookies


def redact_proxy_url(proxy_url):
    """Redact a proxy URL that may embed ``user:pass@host`` userinfo."""
    return redact_url(proxy_url)


def redact_proxy(proxy):
    """Redact a proxy dict (URL userinfo plus username/password fields)."""
    if proxy is None:
        return None
    if isinstance(proxy, str):
        return redact_url(proxy)
    if not isinstance(proxy, dict):
        return proxy
    out = {}
    for key, value in proxy.items():
        if key in ('username', 'password') and isinstance(value, str) and value:
            out[key] = REDACTED
        elif key == 'url' and isinstance(value, str):
            out[key] = redact_url(value)
        elif isinstance(value, str) and _MASK_KEY_RE.search(key):
            out[key] = REDACTED
        else:
            out[key] = value
    return out


_SENSITIVE_HEADERS = re.compile(
    r'(authorization|proxy-authorization|cookie|api[_-]?key|token|secret|session)', re.I
)


def redact_headers(headers):
    """Mask the value of credential-bearing headers, keep the rest."""
    if isinstance(headers, list):
        out = []
        for header in headers:
            if isinstance(header, dict):
                name = header.get('name', header.get('header', ''))
                if isinstance(name, str) and _SENSITIVE_HEADERS.search(name):
                    out.append({k: (REDACTED if k in ('value', 'val') else v)
                                for k, v in header.items()})
                else:
                    out.append(header)
            else:
                out.append(header)
        return out
    if isinstance(headers, dict):
        out = {}
        for name, value in headers.items():
            if isinstance(name, str) and _SENSITIVE_HEADERS.search(name):
                out[name] = REDACTED
            elif isinstance(value, str) and _MASK_KEY_RE.search(name):
                out[name] = REDACTED
            else:
                out[name] = value
        return out
    if isinstance(headers, str):
        return REDACTED
    return headers


def _mask_scalars(data, depth=0):
    """Recursively replace values of secret-looking scalar keys.

    Lists are left untouched on purpose: ``cookies`` / ``sessions`` are owned
    by the helpers that know their structure.
    """
    if not isinstance(data, dict) or depth > 4:
        return data
    out = {}
    for key, value in data.items():
        if key == 'session' and value:
            out[key] = REDACTED
        elif isinstance(value, str) and value and _MASK_KEY_RE.search(str(key)):
            out[key] = REDACTED
        elif isinstance(value, dict):
            out[key] = _mask_scalars(value, depth + 1)
        else:
            out[key] = value
    return out


def sanitize_request(data):
    """Return a copy of a /v1 *request* dict that is safe to log.

    Masks URL query values, ``postData`` values, cookie values, proxy
    credentials and credential-bearing headers, then sweeps any remaining
    secret-looking scalar key (``token``, ``api_key``, ...).
    """
    if not isinstance(data, dict):
        return data
    out = dict(data)
    if isinstance(out.get('url'), str):
        out['url'] = redact_url(out['url'])
    if 'postData' in out:
        out['postData'] = redact_post_data(out['postData'])
    if 'cookies' in out:
        out['cookies'] = redact_cookies(out['cookies'])
    if 'proxy' in out:
        out['proxy'] = redact_proxy(out['proxy'])
    if 'headers' in out:
        out['headers'] = redact_headers(out['headers'])
    return _mask_scalars(out)


def sanitize_response(data):
    """Return a copy of a /v1 *response* dict that is safe to log.

    The response is what the caller asked for, so nothing is redacted in the
    payload itself - only in this log-facing copy: cookie values, the response
    HTML, screenshots and the Turnstile token become placeholders.
    """
    if not isinstance(data, dict):
        return data
    out = dict(data)
    solution = out.get('solution')
    if isinstance(solution, dict):
        sol = dict(solution)
        if 'cookies' in sol:
            sol['cookies'] = redact_cookies(sol['cookies'])
        if isinstance(sol.get('url'), str):
            sol['url'] = redact_url(sol['url'])
        if 'headers' in sol:
            sol['headers'] = redact_headers(sol['headers'])
        for key in ('response', 'screenshot'):
            value = sol.get(key)
            if isinstance(value, str) and value:
                sol[key] = '[redacted %d chars]' % len(value)
        out['solution'] = sol
    if 'sessions' in out and isinstance(out['sessions'], list):
        out['sessions'] = [REDACTED if isinstance(s, str) and s else s for s in out['sessions']]
    # An error message can quote the failing URL straight back.
    if isinstance(out.get('message'), str):
        out['message'] = redact_text(out['message'])
    return _mask_scalars(out)


def redact_json(text):
    """Redact values for JSON-quoted secret keys inside arbitrary text.

    Preserves JSON shape. Handles spaced/compact separators and escaped quotes
    in string values. Matches common secret key names case-insensitively,
    including clientKey/apiKey/access_token/refresh_token/client_secret and
    cookie/set-cookie variants.
    """
    if not isinstance(text, str) or not text:
        return text

    def _repl(m):
        prefix, value = m.group(1), m.group(2)
        if value.startswith('"'):
            return prefix + '"' + REDACTED + '"'
        return prefix + '"' + REDACTED + '"'

    return _JSON_SECRET_KEY_RE.sub(_repl, text)


def _redact_header_lines(text):
    if not isinstance(text, str) or not text:
        return text
    return _HEADER_LINE_RE.sub(lambda m: m.group(1) + REDACTED, text)


def redact_text(text):
    """Mask URLs and inline ``key=value`` secrets inside free-form text."""
    if not isinstance(text, str) or not text:
        return text
    text = redact_json(text)
    text = _redact_header_lines(text)
    text = _URL_RE.sub(lambda m: redact_url(m.group(0)), text)
    return _KV_SECRET_RE.sub(lambda m: m.group(1) + m.group(2) + REDACTED, text)
