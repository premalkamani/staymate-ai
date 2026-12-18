"""Formatting identifiers so they survive text-to-speech and speech recognition.

Booking references are six decimal digits (e.g. "583729"); bookings made before this format exist keep
their legacy "SM" + 6 letters/digits references. Verification codes are four digits (legacy bookings: six).
Both are strings, so leading zeros are kept.
"""

from __future__ import annotations

import re

REFERENCE_ALPHABET = "ACDEFHJKMNPRTUVWXY3479"           # legacy references only
LEGACY_REFERENCE_PATTERN = re.compile(rf"^SM[{REFERENCE_ALPHABET}]{{6}}$")
NUMERIC_REFERENCE_PATTERN = re.compile(r"^\d{6}$")
REFERENCE_PATTERN = re.compile(rf"^(?:SM[{REFERENCE_ALPHABET}]{{6}}|\d{{6}})$")
CODE_PATTERN = re.compile(r"^(?:\d{4}|\d{6})$")          # new: 4 digits; legacy bookings: 6

_NATO = {
    "A": "Alpha", "C": "Charlie", "D": "Delta", "E": "Echo", "F": "Foxtrot", "H": "Hotel",
    "J": "Juliett", "K": "Kilo", "M": "Mike", "N": "November", "P": "Papa", "R": "Romeo",
    "S": "Sierra", "T": "Tango", "U": "Uniform", "V": "Victor", "W": "Whiskey", "X": "X-ray",
    "Y": "Yankee",
}
_DIGITS = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"]

# Spoken forms the model may pass through verbatim ("five eight three", "double seven", "oh", "K as in Kilo").
_WORD_DIGITS = {w: str(i) for i, w in enumerate(_DIGITS)} | {"oh": "0", "o": "0", "nought": "0"}
_WORD_LETTERS = {v.upper().replace("-", ""): k for k, v in _NATO.items()} | {"JULIET": "J", "XRAY": "X"}
_REPEAT = {"double": 2, "triple": 3}


def _normalize_spoken(raw: str, letters: bool) -> str:
    """'five eight three, seven two nine' → '583729'; 'double five' → '55'; with `letters`, 'S M Kilo 7' and
    'K as in Kilo' → 'SMK7'. Tokens it does not know are kept as typed (the format check then decides)."""
    text = re.sub(r"\bx[\s-]ray\b", "xray", raw, flags=re.IGNORECASE)
    text = re.sub(r"\b([A-Za-z])\s+(?:as|for)\s+(?:in\s+)?[A-Za-z]+\b", r"\1", text)   # "K as in Kilo" → "K"
    out: list[str] = []
    repeat = 1
    for tok in re.split(r"[\s,\-_.]+", text):
        if not tok:
            continue
        low = tok.lower()
        if low in _REPEAT:
            repeat = _REPEAT[low]
            continue
        if low in _WORD_DIGITS:
            piece = _WORD_DIGITS[low]
        elif letters and tok.upper().replace("-", "") in _WORD_LETTERS:
            piece = _WORD_LETTERS[tok.upper().replace("-", "")]
        else:
            piece = tok.upper() if letters else tok
        out.append(piece * repeat if len(piece) == 1 else piece)
        repeat = 1
    return "".join(out)


def normalize_reference(raw: str) -> str:
    return _normalize_spoken(raw, letters=True)


def normalize_code(raw: str) -> str:
    return _normalize_spoken(raw, letters=False)


def spell_digits(code: str) -> str:
    """'042913' -> 'zero, four, two, nine, one, three'."""
    return ", ".join(_DIGITS[int(c)] for c in code)


def spell_reference(reference: str) -> str:
    """Numeric '583729' → 'five, eight, three, seven, two, nine'. Legacy 'SMK7P3AX' → 'S, M, K as in Kilo, seven,
    P as in Papa, three, A as in Alpha, X as in X-ray'."""
    if NUMERIC_REFERENCE_PATTERN.match(reference):
        return spell_digits(reference)
    head, rest = reference[:2], reference[2:]
    parts = list(head) + [_DIGITS[int(c)] if c.isdigit() else f"{c} as in {_NATO.get(c, c)}" for c in rest]
    return ", ".join(parts)


def spell_name(name: str) -> str:
    """Letters of each word for speech: "Rahul Patel" → "R, A, H, U, L; P, A, T, E, L". Other characters
    (hyphens, apostrophes, dots) are left out; a name without letters is returned unchanged."""
    words = [[c.upper() for c in w if c.isalpha()] for w in name.split()]
    spelled = "; ".join(", ".join(w) for w in words if w)
    return spelled or name
