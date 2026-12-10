"""Who is asking: the bank customer's own request, for the PSU headers.

A bank call that carries ``Psu-Ip-Address`` / ``Psu-User-Agent`` is *attended*
(the user is in session), one without them is *background* and counts against
the bank's daily cap. Both values come from the real HTTP request or are left
out; nothing here ever supplies one of its own.
"""

from __future__ import annotations

from typing import Any

# Upper bound for a forwarded Psu-User-Agent; real browser UAs stay far below.
PSU_UA_MAX_LEN = 256


def user_agent(request: Any) -> str | None:
    """The request's User-Agent, fit for a header - or None, never a default."""
    headers = getattr(request, "headers", None)
    try:
        value = headers.get("User-Agent") if headers is not None else None
    except Exception:  # an odd header object is no user agent
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    # Control characters (CR/LF above all) would split the header.
    if not value or not value.isprintable():
        return None
    return value[:PSU_UA_MAX_LEN]


def request_psu(request: Any) -> tuple[str | None, str | None]:
    """``(ip, user agent)`` of ``request``; no user agent without an IP.

    ``request.remote`` is the direct-connection IP.  Behind a proxy the real
    IP may be in X-Forwarded-For, but only the direct value is used: a header
    the caller can write is no proof of anything.
    """
    ip = getattr(request, "remote", None) or None
    return ip, (user_agent(request) if ip else None)


def current_psu() -> tuple[str | None, str | None]:
    """:func:`request_psu` of the HTTP request being handled; ``(None, None)`` without one."""
    from homeassistant.helpers.http import current_request

    request = current_request.get()
    return request_psu(request) if request is not None else (None, None)
