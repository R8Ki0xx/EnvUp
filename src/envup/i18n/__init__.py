"""Tiny message catalogue loader.

Every user facing string lives in ``i18n/<lang>/*.json`` as flat dotted keys.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources

DEFAULT_LANG = "zh"
SUPPORTED = ("zh", "en")

_current = DEFAULT_LANG


@lru_cache(maxsize=None)
def catalogue(lang: str) -> dict[str, str]:
    """Return the merged message dictionary of one language."""
    merged: dict[str, str] = {}
    folder = resources.files(__package__) / lang
    for entry in sorted(folder.iterdir(), key=lambda item: item.name):
        if entry.name.endswith(".json"):
            merged.update(json.loads(entry.read_text(encoding="utf-8")))
    return merged


def set_lang(lang: str) -> None:
    global _current
    _current = lang if lang in SUPPORTED else DEFAULT_LANG


def get_lang() -> str:
    return _current


def has(key: str) -> bool:
    return key in catalogue(_current) or key in catalogue(DEFAULT_LANG)


def t(key: str, /, **params: object) -> str:
    """Translate ``key``; unknown keys are returned unchanged."""
    template = catalogue(_current).get(key) or catalogue(DEFAULT_LANG).get(key)
    if template is None:
        return key
    try:
        return template.format(**params)
    except (KeyError, IndexError, ValueError):
        return template
