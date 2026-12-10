"""Every translation has the strings of the English one."""

from __future__ import annotations

import json
from pathlib import Path

# Custom integrations ship their finished translations; English is the reference
TRANSLATIONS = Path(__file__).parent.parent / "custom_components" / "devireg" / "translations"


def _keys(data: dict, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for key, value in data.items():
        if isinstance(value, dict):
            keys |= _keys(value, f"{prefix}{key}.")
        else:
            keys.add(prefix + key)
    return keys


def test_every_translation_has_every_string() -> None:
    expected = _keys(json.loads((TRANSLATIONS / "en.json").read_text()))
    for path in TRANSLATIONS.glob("*.json"):
        assert _keys(json.loads(path.read_text())) == expected, path.name
