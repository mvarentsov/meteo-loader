"""HTTP sessions with bounded requests, pacing and transient-error retries."""

import time
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


class Session(requests.Session):
    """Use bounded requests with pacing and transient-error retries.

    Parameters
    ----------
    timeout : float, default 60
        Default request timeout in seconds; must be positive.
    delay : float, default 0
        Minimum interval between session request calls, in seconds; must be
        nonnegative.
    retries : int, default 3
        Maximum retry count for supported connection errors and responses,
        including 429 and selected 5xx statuses. Retry-After is respected.
    allow_http_fallback : bool, default False
        Allow supporting loaders to try the alternate HTTP/HTTPS scheme after
        a connection error.

    Attributes
    ----------
    default_timeout : float
        Timeout applied when a request has no explicit timeout.
    delay : float
        Configured pause between request calls.
    allow_http_fallback : bool
        Transport fallback flag inspected by supporting loaders.

    Notes
    -----
    This class extends requests.Session. It does not choose provider URLs.
    Alternate-scheme fallback is performed only by get_with_scheme_fallback.
    """

    def __init__(self, *, timeout=60, delay=0, retries=3, allow_http_fallback=False):
        super().__init__()
        if timeout <= 0 or delay < 0 or retries < 0:
            raise ValueError("timeout must be positive; delay and retries nonnegative")
        self.default_timeout = timeout
        self.delay = delay
        self.allow_http_fallback = allow_http_fallback
        self._last_request = None
        self.headers["User-Agent"] = "meteo-loader/0.1.2"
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
        """Apply the configured pause and default timeout to a request."""
        if self._last_request is not None and self.delay:
            time.sleep(max(0, self.delay - (time.monotonic() - self._last_request)))
        self._last_request = time.monotonic()
        kwargs.setdefault("timeout", self.default_timeout)
        return super().request(method, url, **kwargs)


def create_session(**kwargs):
    """Create a caller-owned session for archive requests.

    Parameters
    ----------
    **kwargs
        Session options: timeout=60 seconds, delay=0 seconds, retries=3 and
        allow_http_fallback=False. See Session for their meanings and
        validation.

    Returns
    -------
    Session
        A requests-compatible context manager. Loaders leave a supplied
        session open.

    Raises
    ------
    ValueError
        Timeout, delay or retry values are invalid.

    Notes
    -----
    Use a with block to close the session. When it controls pacing, pass
    request_delay=0 to a batch downloader to avoid an additional period-level
    pause.

    See Also
    --------
    Session
    get_with_scheme_fallback
    """
    return Session(**kwargs)


def get_with_scheme_fallback(session, url, *, timeout=60, **kwargs):
    """GET a URL with an optional alternate-scheme connection retry.

    Parameters
    ----------
    session : requests.Session
        Session to use. Fallback requires its allow_http_fallback attribute to
        be exactly True.
    url : str
        HTTP or HTTPS URL.
    timeout : float, default 60
        Timeout in seconds for each attempt.
    **kwargs
        Other arguments forwarded unchanged to session.get.

    Returns
    -------
    requests.Response
        Response from the original URL or the alternate scheme. The caller is
        responsible for checking HTTP status and content.

    Raises
    ------
    requests.RequestException
        The connection fails without permitted fallback, or the fallback
        request fails.

    Notes
    -----
    Only connection errors and timeouts can trigger fallback. An HTTP denial
    or rate-limit response does not trigger it. Providers choose which
    download steps support this policy.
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
