"""Python port of javranking-extension normalizeCode / toComparisonKey."""

from __future__ import annotations

import re
import unicodedata

_FC2_PPV = re.compile(r"\bFC2[-_\s]*PPV[-_\s]*", re.IGNORECASE)
# space, underscore, em dash, en dash, hyphen
_SEPARATORS_TO_DASH = re.compile(r"[\s_\u2014\u2013-]+")
_SEPARATORS_STRIP = re.compile(r"[\s_\u2014\u2013-]+")
_CATALOG_CODE = re.compile(r"(FC2|[0-9]*[A-Z]+)-?([0-9]+[A-Z]?)")
_QUERY_SEPARATORS = re.compile(r"[\s_\u2010-\u2015-]+")
_INVISIBLE = str.maketrans("", "", "\u200b\u200c\u200d\u2060\ufeff")


def normalize_query(raw: str | None) -> str:
    text = unicodedata.normalize("NFKC", (raw or "").translate(_INVISIBLE))
    return _QUERY_SEPARATORS.sub(" ", text).strip().casefold()


def normalize_code(raw: str | None) -> str:
    """Normalize a video code (NFKC, upper, FC2-PPV, dash/underscore/space runs).

    Mirrors ``normalizeCode`` from aizhimou/javranking-extension.
    """

    if not raw:
        return ""
    text = unicodedata.normalize("NFKC", raw).strip().upper()
    text = _FC2_PPV.sub("FC2-", text)
    text = _SEPARATORS_TO_DASH.sub("-", text)
    return text


def catalog_code_key(raw: str | None) -> str:
    """Key for a complete catalogue number, never a fuzzy title or a substring.

    Keep every digit (including padding), numeric prefix and edition letter.
    Restrict separator removal to the boundary between prefix and serial.
    """
    code = normalize_code(raw)
    match = _CATALOG_CODE.fullmatch(code)
    return f"{match[1]}-{match[2]}" if match else ""


def catalog_date_code(raw: str | None) -> str:
    """Match a complete stored numeric identifier, never a date embedded in a filename."""
    code = (raw or "").strip()
    return code.replace("_", "-") if re.fullmatch(r"[0-9]{6}[-_][0-9]{2,4}", code) else ""


def to_comparison_key(raw: str | None) -> str:
    """Comparison key with separators removed (letters/digits preserved).

    Mirrors ``toComparisonKey`` from aizhimou/javranking-extension.
    """

    if not raw:
        return ""
    text = unicodedata.normalize("NFKC", raw).strip().upper()
    text = _FC2_PPV.sub("FC2-", text)
    text = _SEPARATORS_STRIP.sub("", text)
    return text


def ranking_code_key(raw: str | None) -> str:
    """Match the honors lookup, including FC2-PPV codes with Unicode dashes."""
    return to_comparison_key(normalize_code(raw))


_TOKEN_RUNS = re.compile(r"[A-Z]+|\d+", re.IGNORECASE)


def is_format_equivalent(left: str | None, right: str | None) -> bool:
    """Padding-tolerant catalogue format match (same letter/digit runs after zero-strip).

    ``ABC-001`` ≡ ``ABC001`` ≡ ``abc-1``. Letter serial variants stay distinct
    (``FJIN-106`` ≢ ``FJIN-106A``). Inspired by peer scan semantics; original
    implementation not copied.
    """

    if not left or not right:
        return False
    return _format_key(left) == _format_key(right)


def _format_key(raw: str) -> str:
    text = unicodedata.normalize("NFKC", raw).strip().upper()
    text = _FC2_PPV.sub("FC2-", text)
    parts: list[str] = []
    for token in _TOKEN_RUNS.findall(text):
        if token.isdigit():
            parts.append(str(int(token)))
        else:
            parts.append(token.upper())
    return "-".join(parts)
