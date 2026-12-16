"""A request timeout is retried like a dropped connection; a cancellation is never swallowed."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.openwrt_ubus.Ubus import interface
from custom_components.openwrt_ubus.Ubus.interface import Ubus

CALL = [SimpleNamespace(rpc_method="call", subsystem="system", method="board", params=None, id=1)]


def _ok_response():
    r = MagicMock()
    r.status = 200
    body = [{"jsonrpc": "2.0", "id": 1, "result": [0, {"x": 1}]}]
    r.text = AsyncMock(return_value=json.dumps(body))
    r.json = AsyncMock(return_value=body)
    return r


def _ubus(post):
    interface.KNOWN_ADDRESSES.clear()
    session = MagicMock()
    session.post = post
    ubus = Ubus("http://192.0.2.1/ubus", "192.0.2.1", "u", "p", session, 5, False)
    ubus.session_id = "s"
    ubus.session_expire = 10**12
    return ubus


async def test_a_timeout_is_retried() -> None:
    calls = []

    async def post(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise asyncio.TimeoutError
        return _ok_response()

    with patch.object(interface.asyncio, "sleep", AsyncMock()):
        await _ubus(post)._batch_call(CALL)
    assert len(calls) == 2


async def test_repeated_timeouts_name_the_error() -> None:
    async def post(**kw):
        raise asyncio.TimeoutError

    with patch.object(interface.asyncio, "sleep", AsyncMock()), pytest.raises(ConnectionError, match="TimeoutError"):
        await _ubus(post)._batch_call(CALL)


async def test_a_cancellation_is_not_swallowed() -> None:
    async def post(**kw):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await _ubus(post)._batch_call(CALL)
