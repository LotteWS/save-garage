# Copyright (C) 2026 LotteWS. GNU GPL v3; see LICENSE.
"""HTTPS for the Xbox cloud branch, with the standard library only (no extra dependency).

Exactly two kinds of request leave this computer:
- titlestorage.xboxlive.com/connectedstorage/... (GTA VI's Connected Storage): handed to the native broker, which signs
  it inside the Xbox app's package and sends it. No credential ever reaches this process.
- <account>.blob.core.windows.net: the upload address Microsoft's title storage returned for one new file (a SAS URL,
  HTTPS only). It is sent directly, without credentials, proxies or redirects.
Anything else is refused before it is sent."""
from __future__ import annotations

import base64
import json
import re
import ssl
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .common import ToolError, now

STORAGE_HOST = 'titlestorage.xboxlive.com'
BLOB_SUFFIX = '.blob.core.windows.net'
MAX_RESPONSE = 64 * 1024 * 1024                  # a GTA VI save is a few MB; nothing the service answers is near this


class Headers(dict):
    """Response headers, by lower-case name."""
    def __init__(self, items=()):
        super().__init__((str(k).lower(), str(v)) for k, v in dict(items).items())

    def get(self, key, default=None):
        return super().get(str(key).lower(), default)

    def __getitem__(self, key):
        return super().__getitem__(str(key).lower())

    def __contains__(self, key):
        return super().__contains__(str(key).lower())


class Response:
    def __init__(self, status, headers, content):
        self.status_code, self.headers, self.content = int(status), Headers(headers), bytes(content)

    def json(self):
        return json.loads(self.content)


class ServiceError(ToolError):
    def __init__(self, stage, status, code=None, description=None):
        self.stage, self.status, self.code = stage, status, code
        self.description = description
        super().__init__(f"{stage}: HTTP {status}, service code={code or 'unknown'}" + (f"; {description}" if description else ''))


def error_description(response):
    try:
        p = response.json()
        if isinstance(p, str):
            p = json.loads(p)
        if not isinstance(p, dict):
            return None
        value = p.get('description') or p.get('Description') or p.get('message') or p.get('Message')
        if not isinstance(value, str):
            return None
        # Suppress authentication-related text and redact URLs/opaque long strings.
        if re.search(r'(?i)token|cookie|secret|password|ticket|signature|private.?key|bearer', value):
            return '[authentication details omitted]'
        value = re.sub(r'https?://\S+|[A-Za-z0-9_+/=-]{48,}', '[redacted]', value)
        return value[:300]
    except (ValueError, TypeError):
        return None


def error_code(response):
    try:
        p = response.json()
        if isinstance(p, dict):
            for key in ("code", "Code", "XErr", "error"):
                value = p.get(key)
                if isinstance(value, dict):
                    value = value.get("code")
                if value is not None:
                    value = str(value)
                    return value if re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value) else "unrecognized"
    except ValueError:
        pass
    if response.content.lstrip().startswith(b"<"):
        try:
            from xml.etree.ElementTree import fromstring
            value = fromstring(response.content).findtext("Code")
            if value and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value):
                return value
        except Exception:
            pass
    value = response.headers.get("x-ms-error-code") or response.headers.get("x-err")
    return value if value and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", value) else None


class Audit:
    """In memory only, allowlisted fields: never bodies, URLs, headers or credentials. Nothing is written to disk."""
    def __init__(self, *, environment="microsoft-live"):
        self.environment = environment
        self.events = []

    def emit(self, **fields):
        self.events.append({"time_utc": now(), "environment": self.environment, **fields})
        del self.events[:-200]


def check_url(url):
    """Which way a URL may go: 'broker' (Connected Storage), 'blob' (an upload address), or a ToolError."""
    if not isinstance(url, str) or any(c in url for c in '\\# \t\r\n'):
        raise ToolError('Refused an unexpected Xbox cloud address')
    p = urlsplit(url)
    # The query may hold percent-encoded opaque values (a SAS signature, a block ID); the path may not climb or hide one.
    if (p.scheme != 'https' or '@' in p.netloc or p.port not in (None, 443) or not p.hostname
            or re.search(r'(?i)\.\.|//|%2e|%2f|%5c|%00', p.path)):
        raise ToolError('Refused an unexpected Xbox cloud address')
    host = p.hostname.lower()
    if host == STORAGE_HOST and p.path.startswith('/connectedstorage/'):
        return 'broker'
    if host.endswith(BLOB_SUFFIX) and re.fullmatch(r'[a-z0-9]{3,24}', host[:-len(BLOB_SUFFIX)]):
        return 'blob'
    raise ToolError('Refused an unexpected Xbox cloud address')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _direct(method, url, headers, body, timeout):
    """One request to an upload address: TLS verified, no proxy, no cookies, no redirects."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect(),
                                         urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=timeout) as r:
            return Response(r.status, r.headers.items(), r.read(MAX_RESPONSE + 1)[:MAX_RESPONSE])
    except urllib.error.HTTPError as e:
        with e:
            return Response(e.code, e.headers.items() if e.headers else (), e.read(65536))


class Transport:
    """Sends the cloud branch's requests (see the module's docstring)."""
    mock = False

    def __init__(self, broker, *, timeout=60, retries=2, direct=_direct):
        self.broker, self.timeout, self.retries, self.direct = broker, timeout, retries, direct
        self.audit = Audit()

    def close(self):
        if self.broker:
            self.broker.close()

    def _send(self, method, url, headers, body, response_limit=None):
        if check_url(url) == 'broker':
            # The broker adds the credentials; nothing that looks like one is passed to it.
            clean = {k.lower(): v for k, v in (headers or {}).items()
                     if k.lower() not in {'authorization', 'signature', 'host', 'content-length', 'cookie'}}
            command = {'command': 'http', 'method': method, 'url': url, 'headers': clean,
                       'body_base64': base64.b64encode(body or b'').decode()}
            if response_limit is not None:
                command['response_limit'] = response_limit
            reply = self.broker.exchange(command)
            return Response(reply['status'], reply.get('headers') or {}, base64.b64decode(reply.get('body_base64') or ''))
        return self.direct(method, url, headers, body, self.timeout)

    def request(self, method, url, *, stage, headers=None, data=None, json_body=None, expected=(200,), retry=False, response_limit=None):
        if response_limit is not None and (method != 'GET' or type(response_limit) is not int or not 0 < response_limit <= 4096):
            raise ToolError('Invalid preview request')
        body = json.dumps(json_body, separators=(",", ":")).encode() if json_body is not None else data
        for attempt in range(self.retries + 1):
            try:
                r = self._send(method, url, headers, body, response_limit) if response_limit is not None else self._send(method, url, headers, body)
            except (OSError, ssl.SSLError) as exc:
                self.audit.emit(stage=stage, method=method, status=None, error_type=type(exc).__name__, attempt=attempt)
                if retry and attempt < self.retries:
                    time.sleep(min(0.1 * 2**attempt, 1))
                    continue
                raise ToolError(f"{stage}: network failure ({type(exc).__name__})") from None
            self.audit.emit(stage=stage, method=method, host=urlsplit(url).hostname, status=r.status_code)
            if r.status_code in expected:
                return r
            if retry and r.status_code in {429, 500, 502, 503, 504} and attempt < self.retries:
                try:
                    seconds = float(r.headers.get("retry-after", "0.1"))
                except ValueError:
                    seconds = 1
                if seconds > 30:
                    raise ServiceError(stage, r.status_code, error_code(r), error_description(r))
                time.sleep(max(0, seconds))
                continue
            raise ServiceError(stage, r.status_code, error_code(r), error_description(r))
