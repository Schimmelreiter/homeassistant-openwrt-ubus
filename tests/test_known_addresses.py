"""A router stays reachable by its last known address while its host name does not resolve."""

from __future__ import annotations

import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from custom_components.openwrt_ubus.Ubus import interface
from custom_components.openwrt_ubus.Ubus.interface import Ubus


def _dns_error():
    return aiohttp.ClientConnectorDNSError(
        connection_key=SimpleNamespace(host="router.home", port=80, ssl=False, is_ssl=False),
        os_error=socket.gaierror(-2, "Domain name not found"),
    )


def _ok_response():
    r = MagicMock()
    r.status = 200
    body = [{"jsonrpc": "2.0", "id": 1, "result": [0, {"x": 1}]}]
    r.text = AsyncMock(return_value=json.dumps(body))
    r.json = AsyncMock(return_value=body)
    return r


async def test_falls_back_to_the_last_known_address(monkeypatch) -> None:
    interface.KNOWN_ADDRESSES.clear()
    interface.KNOWN_ADDRESSES["router.home"] = "192.0.2.1"
    session = MagicMock()
    calls = []

    async def post(**kw):
        calls.append(kw)
        if "router.home" in kw["url"]:
            raise _dns_error()
        return _ok_response()

    session.post = post
    ubus = Ubus("http://router.home/ubus", "router.home", "u", "p", session, 5, False)
    ubus.session_id = "s"
    ubus.session_expire = 10**12

    async def no_system_dns(*a, **k):
        raise socket.gaierror(-2, "no")

    loop = __import__("asyncio").get_running_loop()
    with patch.object(loop, "getaddrinfo", no_system_dns):
        url, headers = ubus._target("192.0.2.1")
        assert url == "http://192.0.2.1/ubus" and headers == {"Host": "router.home"}
        await ubus._batch_call([SimpleNamespace(rpc_method="call", subsystem="system", method="board", params=None, id=1)])
    assert [c["url"] for c in calls] == ["http://router.home/ubus", "http://192.0.2.1/ubus"]
    assert calls[1]["headers"] == {"Host": "router.home"}
    assert ubus._using_address == "192.0.2.1"


async def test_learns_the_address_and_tells_listeners() -> None:
    interface.KNOWN_ADDRESSES.clear()
    seen = []
    interface.ADDRESS_LISTENERS.append(lambda h, a: seen.append((h, a)))
    try:
        ubus = Ubus("http://router.home/ubus", "router.home", "u", "p", MagicMock(), 5, False)

        async def resolve(host, port, **kw):
            return [(socket.AF_INET6, 1, 6, "", ("2001:db8::1", 0, 0, 0)), (socket.AF_INET, 1, 6, "", ("192.0.2.7", 0))]

        loop = __import__("asyncio").get_running_loop()
        with patch.object(loop, "getaddrinfo", resolve):
            await ubus._remember_address()
            await ubus._remember_address()   # within 10 minutes: not asked again
        assert interface.KNOWN_ADDRESSES == {"router.home": "192.0.2.7"}
        assert seen == [("router.home", "192.0.2.7")]
    finally:
        interface.ADDRESS_LISTENERS.clear()


async def test_ip_literal_hosts_need_nothing() -> None:
    ubus = Ubus("http://192.0.2.9/ubus", "192.0.2.9", "u", "p", MagicMock(), 5, False)
    assert await ubus._fallback_address() is None


async def test_failing_lookup_while_remembering_does_not_fail_the_request() -> None:
    """Any error from the resolver (not only OSError) is ignored: the request itself worked."""
    interface.KNOWN_ADDRESSES.clear()
    ubus = Ubus("http://router.home/ubus", "router.home", "u", "p", MagicMock(), 5, False)

    async def broken(host, port, **kw):
        raise RuntimeError("resolver unavailable")

    loop = __import__("asyncio").get_running_loop()
    with patch.object(loop, "getaddrinfo", broken):
        await ubus._remember_address()
    assert interface.KNOWN_ADDRESSES == {}
