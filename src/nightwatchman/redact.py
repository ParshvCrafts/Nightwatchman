"""Make a stranger's text safe to pass on: no terminal control codes, and secrets masked before a model sees them.

Masking is pattern matching: it catches common shapes, not every secret.
"""
from __future__ import annotations

import re

# Strangers choose the text, so no pattern may start over at every character of a long run: that takes hours on one line.
# Order matters: whole blocks and headers first, then key shapes, then name=value.
KEY_SHAPES = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|xox[abprs]-[\w-]{10,}"
    r"|AIza[\w-]{35}|AKIA[0-9A-Z]{16}|\d{8,10}:AA[\w-]{33})|(?<![\w-])eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{4,}")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)")
PATTERNS = [
    PRIVATE_KEY,
    re.compile(r"(?m)(?:^[A-Za-z0-9+/=]{16,}\n)+-----END [A-Z ]*PRIVATE KEY-----"),        # its first lines came earlier
    re.compile(r"(?m)^[A-Za-z0-9+/]{60,}={0,2}$"),                                         # its middle
    re.compile(r"(?im)^(.*?\b(?:proxy-)?(?:authorization|set-cookie|cookie)\s*:\s*).+$"),
    KEY_SHAPES,
    re.compile(r"(?i)\b((?:bearer|basic)\s+)[\w.~+/-]{8,}=*"),
    re.compile(r"(?i)((?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)"
               r"[\w.-]{0,40}[\"']?\s{0,5}[=:]\s{0,5})(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;]+)"),
    re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,20}://[^\s/:@]*:)[^\s/@]+(?=@)"),
]


CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]")


def clean(text: str) -> str:
    """Without colours and other terminal codes. They would hide a word like ERROR from a search, and act on your screen."""
    return CONTROL.sub("", text)


def redact(text: str) -> str:
    out = text or ""
    for rx in PATTERNS:
        out = rx.sub(lambda m: (m.group(1) if m.re.groups and m.group(1) else "") + "[REDACTED]", out)
    return out


def has_key(text: str) -> bool:
    """A real key shape (not merely a line that says `token=`), for scanning a diff."""
    return bool(KEY_SHAPES.search(text) or PRIVATE_KEY.search(text))
