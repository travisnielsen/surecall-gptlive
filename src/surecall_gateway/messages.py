"""Locale-aware catalog of the scripted text the gateway sends to GPT-Live."""

from __future__ import annotations

import json
import unicodedata
from importlib.resources import files
from string import Formatter
from typing import Any


def _placeholders(template: str) -> set[str]:
    return {field for _, field, _, _ in Formatter().parse(template) if field is not None}


def validate_catalog(catalog: dict[str, Any]) -> None:
    """Every locale needs all spoken text; guidance may fall back to the default locale."""
    locales = catalog["locales"]
    default = locales[catalog["default_locale"]]
    for name, locale in locales.items():
        if "DEFAULT" not in locale.get("status_labels", {}):
            raise ValueError(f"locale {name} is missing the DEFAULT status label")
        missing = set(default["spoken"]) - set(locale["spoken"])
        if missing:
            raise ValueError(f"locale {name} is missing spoken messages: {sorted(missing)}")
        for section in ("spoken", "guidance"):
            for key, template in locale.get(section, {}).items():
                if key not in default[section]:
                    raise ValueError(f"locale {name} has unknown {section} message: {key}")
                if _placeholders(template) != _placeholders(default[section][key]):
                    raise ValueError(f"locale {name} has mismatched placeholders: {key}")


_CATALOG: dict[str, Any] = json.loads(
    files("surecall_gateway").joinpath("messages.json").read_text(encoding="utf-8")
)
validate_catalog(_CATALOG)
DEFAULT_LOCALE: str = _CATALOG["default_locale"]


def spoken(key: str, /, *, locale: str = DEFAULT_LOCALE, **tokens: object) -> str:
    """Text intended to be heard by the caller."""
    return _CATALOG["locales"][locale]["spoken"][key].format(**tokens)


def guidance(key: str, /, *, locale: str = DEFAULT_LOCALE, **tokens: object) -> str:
    """Instructions for the model; not intended to be read aloud."""
    template = _CATALOG["locales"][locale].get("guidance", {}).get(key)
    if template is None:
        template = _CATALOG["locales"][DEFAULT_LOCALE]["guidance"][key]
    return template.format(**tokens)


def status_label(status: str, *, locale: str = DEFAULT_LOCALE) -> str:
    """Unlisted status codes get the locale's generic label rather than being voiced raw."""
    labels = _CATALOG["locales"][locale]["status_labels"]
    return labels.get(status.strip().upper(), labels["DEFAULT"])


def speakable(text: str) -> str:
    """Remove what voice output tends to mangle or drop: identifiers, links and symbols."""
    words = []
    for word in text.split():
        if "://" in word or "@" in word:
            continue
        if len(word) > 10 and any(character.isdigit() for character in word):
            continue
        word = "".join(
            character for character in word
            if unicodedata.category(character)[0] in "LMN" or character in ".,;:'’?!()-/&"
        )
        if word:
            words.append(word)
    return " ".join(words)
