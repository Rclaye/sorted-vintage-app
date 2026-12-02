"""Secrets and personal data are replaced before any text reaches a prompt or a saved file."""

import re

REDACTIONS = [
    (re.compile(r"whsec_[A-Za-z0-9_]+"), "[REDACTED_WEBHOOK_SECRET]"),
    (re.compile(r"\b(sk|rk)_(test|live)_[A-Za-z0-9]+"), "[REDACTED_STRIPE_KEY]"),
    (re.compile(r"\bpk_(test|live)_[A-Za-z0-9]+"), "[REDACTED_PUBLISHABLE_KEY]"),
    (re.compile(r"\bpi_[A-Za-z0-9]+_secret_[A-Za-z0-9]+"), "[REDACTED_CLIENT_SECRET]"),
    (
        re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
        "[REDACTED_JWT]",
    ),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(
            r'(?i)("?(password|passwd|secret|token|api_key|authorization)"?\s*[:=]\s*"?)[^",\s}]+'
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
]

# The patterns that must never survive into a prompt: checked again just before sending.
SECRET_SHAPES = [pattern for pattern, _ in REDACTIONS[:5]]


def redact(text: str) -> str:
    for pattern, replacement in REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def assert_clean(text: str) -> None:
    """Raises if secret-shaped text is still present (a redaction bug, never sent on)."""
    for pattern in SECRET_SHAPES:
        if pattern.search(text):
            raise ValueError(f"secret-shaped text left after redaction ({pattern.pattern[:20]}…)")
