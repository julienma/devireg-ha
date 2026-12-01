"""Import every platform and fail on Home Assistant deprecation warnings.

Home Assistant reports deprecated entity members when a class is defined,
so importing the modules is enough. Run against the newest Home Assistant
release, ahead of the test package that pins an older one:

    pip install homeassistant PyNaCl && python script/check_deprecations.py
"""

from __future__ import annotations

import importlib
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        if "deprecat" in message.lower():
            self.messages.append(message)


def main() -> int:
    collector = _Collector()
    logging.getLogger().addHandler(collector)
    package = Path(__file__).parent.parent / "custom_components" / "devireg"
    for path in sorted(package.glob("*.py")):
        importlib.import_module(f"custom_components.devireg.{path.stem}")
    from homeassistant.const import __version__

    if collector.messages:
        print(f"Home Assistant {__version__}: deprecations found")
        for message in collector.messages:
            print(f"- {message}")
        return 1
    print(f"Home Assistant {__version__}: no deprecation warnings")
    return 0


if __name__ == "__main__":
    sys.exit(main())
