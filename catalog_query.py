"""Build a literal, field-aware FTS5 query shared by the offline catalogs."""

import re
from unicodedata import normalize


def _terms(prefix, text):
    clauses = []
    for token in re.findall(r"[^\W_]+\*?", text[:256])[:20]:
        suffix = "*" if token.endswith("*") else ""
        clauses.append(prefix + '"' + token.rstrip("*") + '"' + suffix)
    return " AND ".join(clauses)


def match_expression(q, title, author):
    clauses = []
    for prefix, text in [("", q), ("title:", title), ("author:", author)]:
        # Compose before splitting so a combining mark can't split a word.
        # Older indexes can still require the original spelling.
        text = text[:256]
        composed = normalize("NFC", text)
        clause = _terms(prefix, composed)
        if composed != text:
            original = _terms(prefix, text)
            if original and original != clause:
                clause = f"({clause} OR {original})" if clause else original
        if clause:
            clauses.append(clause)
    return " AND ".join(clauses)
