"""Shared fixtures."""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components in every test."""
    yield


@pytest.fixture(autouse=True)
def no_dns(monkeypatch):
    """Never resolve the real grid hostname in tests."""
    from custom_components.devireg.sdg import grid

    async def lookup(hostname: str) -> list[str]:
        return []

    monkeypatch.setattr(grid, "_lookup", lookup)


@pytest.fixture(autouse=True)
def no_startup_spacing(monkeypatch):
    """Connect thermostats at once in tests."""
    from custom_components.devireg import api

    monkeypatch.setattr(api, "STARTUP_SPACING", 0)


@pytest.fixture(autouse=True)
def quick_state_confirmation(monkeypatch):
    """The fake thermostats do not answer reads: do not wait for a state."""
    from custom_components.devireg import api

    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.05)
