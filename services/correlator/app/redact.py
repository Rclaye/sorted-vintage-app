"""Removes secrets and personal data from log text before it is mined, stored or sent (FR-012).

Covers the 10 classes in infra specs/002-change-correlation/spec.md. It started as a copy of
tools/explainer/explainer/redact.py and is stricter about values: quoted values with spaces, commas
or escaped quotes, JSON inside JSON, single quotes, URL-encoded text and cut-off lines. When the
end of a secret is unclear, it removes too much rather than too little.
"""

import re

_FIELD = r"(?:password|passwd|secret|token|api[_-]?key|authorization)"

# Order matters: the specific shapes first, so their placeholders say what was there.
_REDACTIONS = [
    (re.compile(r"whsec_[A-Za-z0-9_]+"), "[REDACTED_WEBHOOK_SECRET]"),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:sk|rk)_(?:org_)?(?:test|live)_[A-Za-z0-9_]+"),
        "[REDACTED_STRIPE_KEY]",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])pk_(?:test|live)_[A-Za-z0-9_]+"),
        "[REDACTED_PUBLISHABLE_KEY]",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])(?:pi|seti)_[A-Za-z0-9]+_secret_[A-Za-z0-9]+"),
        "[REDACTED_CLIENT_SECRET]",
    ),
    # "eyJ" is the start of base64 JSON. The later parts are optional: a long line may be cut.
    (re.compile(r"eyJ[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]*){0,2}"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)(bearer(?:\s+|%20))[A-Za-z0-9._~+/=-]+"), r"\1[REDACTED_TOKEN]"),
    # A quoted field, up to its own closing quote (\" inside escaped JSON) or the end of the text.
    (
        re.compile(
            rf"(?is)({_FIELD}(?:\\*[\"'])?\s*[:=]\s*)(?P<quote>\\*[\"']).*?"
            r"(?:(?<!\\)(?P=quote)|\Z)"
        ),
        r"\1\g<quote>[REDACTED]\g<quote>",
    ),
    # An unquoted field: a query parameter, a header, or key=value text.
    (
        re.compile(
            rf"(?i)({_FIELD}(?:\\*[\"'])?\s*(?:[:=]|%3A|%3D)\s*)"
            r"(?!\\*[\"'])(?:(?:bearer|basic|digest)\s+)?[^\s&\"'\\]+"
        ),
        r"\1[REDACTED]",
    ),
    # A password inside a connection URL: scheme://user:password@host.
    (re.compile(r"(://[^\s:/@]*:)[^\s/@]+(?=@)"), r"\1[REDACTED]"),
    (
        re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+(?:@|%40)[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
        "[REDACTED_EMAIL]",
    ),
]


class UnredactedTextError(ValueError):
    """Text about to be stored or sent still holds something redact() would remove."""


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def assert_clean(text: str) -> None:
    """The last check before storing or sending: raises if any of the classes is still present."""
    if redact(text) != text:
        # Never quote the text here: this message is logged.
        raise UnredactedTextError("text still holds a secret or personal data after redaction")
