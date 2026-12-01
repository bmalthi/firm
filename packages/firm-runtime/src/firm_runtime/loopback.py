"""The host's HTTP to its own servers on 127.0.0.1.

urllib's default opener sends a request through whatever proxy the environment names
(``http_proxy``, ``all_proxy``), even for 127.0.0.1, credentials and all. A request made
here never leaves the host: no proxy is consulted and no redirect followed, so what it
carries, such as the owner's console cookie, reaches only the port it was meant for.
Calls to other hosts (GitHub, OAuth) are not made here.
"""

import urllib.request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: the answer is the probed server's own or none."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def open_loopback(port: int, path: str, *, headers=None, timeout: float):
    """GET ``path`` from this host's own server on ``127.0.0.1:port``.

    Returns urllib's response; a non-2xx answer, a redirect included, raises
    ``urllib.error.HTTPError``, and a server that is not there raises ``OSError``.
    """
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("A loopback port is an integer from 1 to 65535")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("A loopback path starts with /")
    authority = f"127.0.0.1:{port}"
    request = urllib.request.Request(
        f"http://{authority}{path}", headers={**(headers or {}), "Host": authority}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    return opener.open(request, timeout=timeout)
