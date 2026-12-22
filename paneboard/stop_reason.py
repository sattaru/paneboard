"""Plain-English reason a session stopped, from the last error-looking text. Pure, stdlib only.

classify(text) returns None or {"reason": key, "label": short label}. Only the label is meant for display;
callers must never surface the raw text.
"""
import re

TAIL_CHARS = 4000


def _code(*codes):
    """A bare HTTP status code, not inside a longer number, word, version or decimal."""
    return r"(?<![A-Za-z0-9._\-])(?:%s)(?![A-Za-z0-9\-]|[.,]\d)" % "|".join(codes)


_RULES = (
    ("context_full", "Context window full", re.compile(
        r"context (?:length|window)|prompt is too long|maximum context|too many tokens|"
        r"context_length_exceeded|token limit exceeded|input is too long", re.I)),
    ("login_expired", "Login expired", re.compile(
        _code("401", "403") + r"|invalid (?:x-)?api[ _-]?key|unauthori[sz]ed|authentication[_ ]?(?:error|failed)|"
        r"(?:oauth )?token (?:has )?expired|session expired|please (?:run )?/?login|not logged in|"
        r"login (?:required|expired)|forbidden", re.I)),
    ("quota", "Usage quota reached", re.compile(
        _code("402") + r"|credit balance|insufficient[_ ](?:quota|credits?|funds)|quota (?:exceeded|reached)|"
        r"exceeded your (?:current )?quota|usage limit|out of credits", re.I)),
    ("rate_limited", "Rate limited, retry later", re.compile(
        _code("429", "529") + r"|rate[ _-]?limit|too many requests|overloaded|resource[_ ]exhausted", re.I)),
    ("provider_error", "Provider error", re.compile(
        _code("500", "502", "503", "504") + r"|internal server error|bad gateway|service unavailable|"
        r"gateway time-?out|api_error|server error", re.I)),
    ("network", "Network problem", re.compile(
        r"\b(?:ECONNRESET|ETIMEDOUT|ECONNREFUSED|ENOTFOUND|EAI_AGAIN|EPIPE)\b|socket hang up|"
        r"network (?:error|is unreachable|connection)|connection (?:reset|refused|timed out|error)|"
        r"fetch failed|getaddrinfo|dns lookup", re.I)),
)


_ERROR_REPLY_MAX = 500
_ERROR_MARK = re.compile(r"\b(?:api error|error[:\s]|request failed|failed|status[: ]\d|http[ /]?\d|exceeded|expired|unavailable|overloaded|refused|timed out)\b", re.I)


def looks_like_error_reply(text):
    """A normal answer that merely mentions a rate limit is not a failure. Only a short reply that reads like an error counts."""
    return isinstance(text, str) and 0 < len(text.strip()) <= _ERROR_REPLY_MAX and bool(_ERROR_MARK.search(text))


def classify(text):
    if not isinstance(text, str) or not text:
        return None
    tail = text[-TAIL_CHARS:]
    for key, label, rx in _RULES:
        if rx.search(tail):
            return {"reason": key, "label": label}
    return None
