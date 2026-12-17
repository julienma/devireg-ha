"""Dated vacations inside Home Assistant: the actions and the attributes."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code, ControlState

from .test_climate import house_with
from .test_protocol import _packet


def _soon(**delta) -> datetime:
    return dt_util.utcnow().replace(microsecond=0) + timedelta(**delta)


def _period(start: datetime | None, end: datetime | None, planned: bool = True) -> bytes:
    return _packet(
        Code.SCHEDULER_AWAY, dominion.encode_date(start) + dominion.encode_date(end)
    ) + _packet(Code.SCHEDULER_AWAY_ISPLANNED, b"\x01" if planned else b"\x00")


async def test_a_planned_vacation_is_shown(hass: HomeAssistant, socket_enabled) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME, _period(start, end)):
        attributes = hass.states.get("climate.bathroom").attributes
        assert attributes["vacation_start"] == start
        assert attributes["vacation_end"] == end


async def test_a_past_period_is_not_shown(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _period(_soon(days=-8), _soon(days=-1))):
        attributes = hass.states.get("climate.bathroom").attributes
        assert attributes["vacation_start"] is None
        assert attributes["vacation_end"] is None
