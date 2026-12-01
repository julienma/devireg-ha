"""The translation files stay in step with strings.json."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).parent.parent / "custom_components" / "devireg"


def _keys(data: dict, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for key, value in data.items():
        if isinstance(value, dict):
            keys |= _keys(value, f"{prefix}{key}.")
        else:
            keys.add(prefix + key)
    return keys


def test_english_translation_is_strings_json() -> None:
    strings = json.loads((ROOT / "strings.json").read_text())
    assert json.loads((ROOT / "translations" / "en.json").read_text()) == strings


def test_every_translation_has_every_string() -> None:
    expected = _keys(json.loads((ROOT / "strings.json").read_text()))
    for path in (ROOT / "translations").glob("*.json"):
        assert _keys(json.loads(path.read_text())) == expected, path.name
