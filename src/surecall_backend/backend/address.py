from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Address:
    street_number: str = ""
    street_name: str = ""
    city: str = ""


_STREET_SUFFIXES = {
    "av": "avenue",
    "ave": "avenue",
    "blvd": "boulevard",
    "dr": "drive",
    "ln": "lane",
    "rd": "road",
    "st": "street",
}
_PLACEHOLDERS = {
    "missing street number",
    "missing street name",
    "missing city",
    "n a",
    "none",
    "not available",
    "not provided",
    "unknown",
}
_LEADING_NUMBER = re.compile(r"^\s*(\d[\w/-]*)\s+(\S.*)$")


def _normalize(value: str, *, street: bool = False) -> str:
    value = unicodedata.normalize("NFKD", value)
    words = re.findall(
        r"[a-z0-9]+",
        "".join(char for char in value if not unicodedata.combining(char)).casefold(),
    )
    if street and words:
        if len(words) > 1:
            words[0] = {"st": "saint", "dr": "doctor"}.get(words[0], words[0])
        words[-1] = _STREET_SUFFIXES.get(words[-1], words[-1])
    return " ".join(words)


def _canonical(address: Address) -> tuple[str, str, str]:
    number, street = address.street_number.strip(), address.street_name.strip()
    leading = _LEADING_NUMBER.match(street)
    if leading:
        embedded, remainder = leading.groups()
        if not number or _normalize(number) in _PLACEHOLDERS:
            number, street = embedded, remainder
        elif _normalize(number) == _normalize(embedded):
            street = remainder
    return _normalize(number), _normalize(street, street=True), _normalize(address.city)


def address_matches(stored: Address, supplied: Address) -> bool:
    """Compare fields only; this does not establish a caller or authorize a session."""
    stored_fields = _canonical(stored)
    supplied_fields = _canonical(supplied)
    matches = 0
    for left, right in zip(stored_fields, supplied_fields, strict=True):
        if not right or right in _PLACEHOLDERS:
            continue
        if not left or left in _PLACEHOLDERS or left != right:
            return False
        matches += 1
    return matches >= 2
