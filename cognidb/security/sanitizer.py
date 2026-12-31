"""Input sanitization utilities."""

from __future__ import annotations

import re
import unicodedata

# Control, format, private-use, surrogate and unassigned characters.
_HIDDEN = frozenset({"Cc", "Cf", "Co", "Cs", "Cn"})
# Zero-width (non-)joiners are ordinary spelling in Indic and Persian text.
_JOINERS = "\u200c\u200d"


class InputSanitizer:
    """Sanitizes the two untrusted inputs CogniDB actually handles:

    1. the natural-language question sent to the LLM, and
    2. database identifiers used when building schema-introspection helpers.

    Values are never sanitized for SQL here — they are bound as parameters by the
    renderer/driver (see the intent renderer). String escaping is a driver concern.
    """

    MAX_NATURAL_LANGUAGE_LENGTH = 2000
    MAX_IDENTIFIER_LENGTH = 64

    @staticmethod
    def sanitize_natural_language(query: str) -> str:
        """Normalize a question before it is sent to the LLM.

        Control and invisible formatting characters are dropped and whitespace is
        collapsed. Everything else is kept: ``>``, ``&``, accents and non-Latin
        scripts carry meaning, and stripping them silently changed the question.
        """
        if not query:
            return ""

        query = unicodedata.normalize("NFC", query)
        query = "".join(
            " " if ch.isspace() else ch
            for ch in query
            if ch.isspace() or ch in _JOINERS or unicodedata.category(ch) not in _HIDDEN
        )
        query = " ".join(query.split())
        return query[: InputSanitizer.MAX_NATURAL_LANGUAGE_LENGTH].strip()

    @staticmethod
    def sanitize_identifier(identifier: str) -> str:
        """Sanitize a database identifier (table/column name).

        Raises:
            ValueError: if the identifier is empty or has no valid characters.
        """
        if not identifier:
            raise ValueError("Identifier cannot be empty")

        identifier = re.sub(r"[^a-zA-Z0-9_]", "", identifier)
        if not re.match(r"^[a-zA-Z_]", identifier):
            identifier = f"_{identifier}"
        identifier = identifier[: InputSanitizer.MAX_IDENTIFIER_LENGTH]

        if not identifier:
            raise ValueError("Identifier contains no valid characters")

        return identifier
