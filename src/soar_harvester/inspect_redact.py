from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_SENSITIVE_KEYS = {
    "access_token",
    "auth",
    "authorization",
    "code",
    "expires",
    "signature",
    "sig",
    "token",
    "x-amz-signature",
}


def redact_url(value: str) -> str:
    split = urlsplit(value)
    if not split.query:
        return value
    pairs = []
    for key, raw_value in parse_qsl(split.query, keep_blank_values=True):
        redacted = "<redacted>" if key.lower() in _SENSITIVE_KEYS else raw_value
        pairs.append((key, redacted))
    return urlunsplit(
        (split.scheme, split.netloc, split.path, urlencode(pairs), split.fragment)
    )
