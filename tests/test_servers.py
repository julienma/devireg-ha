"""Tests for the list of grid servers: built-in addresses plus DNS."""

from __future__ import annotations

import asyncio
import logging

import pytest

from custom_components.devireg.sdg import grid as grid_module
from custom_components.devireg.sdg.grid import DANFOSS_SERVERS, resolve_servers

# conftest replaces DNS lookups in every test; keep the real one for the timeout test
REAL_LOOKUP = grid_module._lookup


def test_builtin_servers_are_the_eight_known_ones() -> None:
    assert sorted(host for host, _ in DANFOSS_SERVERS) == sorted(
        [
            "77.66.11.90",
            "77.66.11.92",
            "77.66.7.41",
            "77.66.7.42",
            "5.179.92.171",
            "5.179.92.172",
            "5.179.92.180",
            "5.179.92.182",
        ]
    )
    assert {port for _, port in DANFOSS_SERVERS} == {443}


async def test_dns_adds_new_servers(monkeypatch, caplog) -> None:
    async def lookup(hostname: str) -> list[str]:
        assert hostname == "mdg-danfoss.hosted.trifork.com"
        return ["77.66.11.90", "192.0.2.10", "192.0.2.10"]

    monkeypatch.setattr(grid_module, "_lookup", lookup)
    caplog.set_level(logging.INFO)

    servers = await resolve_servers()

    assert servers[: len(DANFOSS_SERVERS)] == DANFOSS_SERVERS
    assert servers[len(DANFOSS_SERVERS) :] == [("192.0.2.10", 443)]
    assert "192.0.2.10" in caplog.text


async def test_dns_failure_falls_back_to_builtin_servers(monkeypatch) -> None:
    async def lookup(hostname: str) -> list[str]:
        raise OSError("no network")

    monkeypatch.setattr(grid_module, "_lookup", lookup)
    assert await resolve_servers() == DANFOSS_SERVERS


async def test_slow_dns_does_not_block_the_connection(monkeypatch) -> None:
    async def slow_getaddrinfo(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(grid_module, "_lookup", REAL_LOOKUP)
    monkeypatch.setattr(grid_module, "DNS_TIMEOUT", 0.05)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", slow_getaddrinfo)

    async with asyncio.timeout(2):
        assert await resolve_servers() == DANFOSS_SERVERS


async def test_explicit_servers_skip_dns(monkeypatch, socket_enabled) -> None:
    """Tests and callers passing servers get exactly those."""

    async def lookup(hostname: str) -> list[str]:
        pytest.fail("DNS must not be used when servers are given")

    monkeypatch.setattr(grid_module, "_lookup", lookup)
    client = grid_module.Grid(grid_module.generate_private_key(), [("127.0.0.1", 9)])
    with pytest.raises(grid_module.SDGError):
        await client.connect(timeout=0.5)
