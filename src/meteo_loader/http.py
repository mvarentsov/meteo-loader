"""HTTP sessions with bounded requests, pacing and transient-error retries."""

import time
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class Session(requests.Session):
    """Requests-compatible session. Provider-specific URLs stay in providers."""

    def __init__(self, *, timeout=60, delay=0, retries=3, allow_http_fallback=False):
        super().__init__()
        if timeout <= 0 or delay < 0 or retries < 0:
            raise ValueError("timeout must be positive; delay and retries nonnegative")
        self.default_timeout = timeout
        self.delay = delay
        self.allow_http_fallback = allow_http_fallback
        self._last_request = None
        self.headers["User-Agent"] = "meteo-loader/0.1.1"
        retry = Retry(
            total=retries,
            backoff_factor=1,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET", "POST"),
            respect_retry_after_header=True,
        )
        self.mount("https://", HTTPAdapter(max_retries=retry))
        self.mount("http://", HTTPAdapter(max_retries=retry))

    def request(self, method, url, **kwargs):
        if self._last_request is not None and self.delay:
            time.sleep(max(0, self.delay - (time.monotonic() - self._last_request)))
        self._last_request = time.monotonic()
        kwargs.setdefault("timeout", self.default_timeout)
        return super().request(method, url, **kwargs)


def create_session(**kwargs):
    """Create a requests-compatible session for use in a with block.

    Keyword Args:
        timeout: Default request timeout in seconds (default 60).
        delay: Minimum seconds between requests (default 0).
        retries: Maximum transient-error retries (default 3), respecting
            Retry-After for supported responses.
        allow_http_fallback: Permit an alternate HTTP/HTTPS scheme after a
            connection failure in supporting loaders (default False).

    Returns:
        Session. Loaders leave caller-supplied sessions open. When this
        session controls pauses, pass request_delay=0 to batch loaders.
    """
    return Session(**kwargs)


def get_with_scheme_fallback(session, url, *, timeout=60, **kwargs):
    """Try another scheme only after a connection failure, when explicitly enabled.

    Providers decide which URLs may use this transport policy. HTTP denials
    and rate limits never trigger a second-scheme request.
    """
    try:
        return session.get(url, timeout=timeout, **kwargs)
    except (requests.ConnectionError, requests.Timeout):
        if getattr(session, "allow_http_fallback", False) is not True:
            raise
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"}:
            raise
        scheme = "http" if parts.scheme == "https" else "https"
        return session.get(urlunsplit(parts._replace(scheme=scheme)), timeout=timeout, **kwargs)
