"""Client for the OpenWrt ubus API."""
import asyncio
import ipaddress
import json
import logging
import socket
import time
from typing import Any, Callable

import aiohttp
from yarl import URL

from .const import (
    API_DEF_DEBUG,
    API_DEF_SESSION_ID,
    API_DEF_TIMEOUT,
    API_DEF_VERIFY,
    API_ERROR,
    API_MESSAGE,
    API_SESSION_METHOD_LOGIN,
    API_PARAM_PASSWORD,
    API_PARAM_USERNAME,
    API_RESULT,
    API_RPC_CALL,
    API_RPC_VERSION,
    API_SUBSYS_SESSION,
    API_UBUS_RPC_SESSION,
    HTTP_STATUS_OK,
    UBUS_ERROR_SUCCESS,
    API_UBUS_RPC_SESSION_EXPIRES,
    _get_error_message,
    API_SESSION_METHOD_DESTROY,
)

_LOGGER = logging.getLogger(__name__)

# Last address each router/AP host name resolved to. Used when name resolution
# fails (for example while Home Assistant's DNS plugin has lost the router as
# upstream and answers NXDOMAIN for local names), so the routers stay reachable.
KNOWN_ADDRESSES: dict[str, str] = {}
# Called with (host, address) when a new address is learned (persisted by __init__).
ADDRESS_LISTENERS: list[Callable[[str, str], None]] = []
_ADDRESS_RECHECK = 600


def _is_name_resolution_error(err: BaseException) -> bool:
    """Return True if the connection failed because the host name did not resolve."""
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", None)
    if dns_error is not None and isinstance(err, dns_error):
        return True
    return isinstance(getattr(err, "os_error", None), socket.gaierror)


def _is_ip_literal(host: str | None) -> bool:
    try:
        ipaddress.ip_address(host or "")
    except ValueError:
        return False
    return True


def _redact_session(session_id: str | None) -> str:
    """Return a safe representation of a session ID for logging."""
    if not session_id:
        return "[no session]"
    return f"[REDACTED ...{session_id[-4:]}]"


class PreparedCall:
    def __init__(
        self,
        rpc_method: str,
        subsystem: str | None = None,
        method: str | None = None,
        params: dict | None = None,
        rpc_id: str | None = None,
    ):
        self.rpc_method = rpc_method
        self.subsystem = subsystem
        self.method = method
        self.params = params
        self.id = rpc_id


class RPCError(RuntimeError):
    """Custom exception for RPC errors."""

    pass


class SessionAccessDenied(PermissionError):
    """rpcd refused a call with "Access denied" (-32002).

    rpcd answers this both for a call the ACL does not allow and for a session
    it no longer knows, for example after rpcd was restarted.
    """


# A refused call triggers at most one new login per interval, so a call the ACL
# really forbids does not log in again on every poll.
RELOGIN_MIN_INTERVAL = 60


class Ubus:
    """Interacts with the OpenWrt ubus API."""

    def __init__(
        self,
        url,
        hostname: str,
        username,
        password,
        session: aiohttp.ClientSession,
        timeout,
        verify,
    ):
        """Init OpenWrt ubus API."""
        self.url = url
        self.hostname = hostname
        self.username = username
        self.password = password
        self.session = session  # Session will be provided externally
        self.timeout = timeout
        self.verify = verify

        self.debug_api = API_DEF_DEBUG
        self.session_id: str | None = None
        self.session_expire = 0
        self._session_timeout = 300
        self._session_created_internally = False
        self._connect_lock = asyncio.Lock()
        self._last_relogin = -RELOGIN_MIN_INTERVAL
        try:
            self._url = URL(url)
        except (TypeError, ValueError):
            self._url = None
        self._address_checked = float("-inf")
        self._using_address: str | None = None

    def set_session(self, session):
        """Set the aiohttp session to use."""
        self.session = session

    async def logout(self):
        """Clear the current session ID."""
        await self._api_call(
            API_RPC_CALL,
            API_SUBSYS_SESSION,
            API_SESSION_METHOD_DESTROY,
        )
        self.session_id = None
        self.session_expire = 0

    def _ensure_session(self):
        """Ensure we have a session, create one if needed."""
        if self.session is None:
            self.session = aiohttp.ClientSession()
            self._session_created_internally = True

    def _session_needs_connect(self) -> bool:
        """Return True when the ubus session is absent or close to expiry."""
        return self.session_id is None or time.time() >= (self.session_expire - 15)

    async def _ensure_session_is_valid(self):
        """Ensure session is still valid (reconnect 15 s before it expires), serialising reconnect attempts with a lock."""
        if self._session_needs_connect():
            async with self._connect_lock:
                # Double-check: another coroutine may have reconnected while we waited
                if self._session_needs_connect():
                    await self.connect()

    async def api_call(
        self,
        rpc_method: str,
        subsystem: str | None = None,
        method: str | None = None,
        params: dict | None = None,
    ) -> dict | list | None:
        """Perform API call."""
        await self._ensure_session_is_valid()
        try:
            return await self._api_call(rpc_method, subsystem, method, params)
        except SessionAccessDenied:
            if not await self._relogin_after_access_denied():
                raise
        return await self._api_call(rpc_method, subsystem, method, params)

    async def batch_call(self, rpcs: list[PreparedCall]) -> list[tuple[str, dict | list | None | Exception]] | None:
        """Execute multiple API calls in a single batch request."""
        await self._ensure_session_is_valid()
        results = await self._batch_call(list(rpcs))
        if results and any(isinstance(result, SessionAccessDenied) for _, result in results):
            if await self._relogin_after_access_denied():
                results = await self._batch_call(list(rpcs))
        return results

    def _target(self, address: str | None) -> tuple[str, dict[str, str] | None]:
        """URL and headers for a request, to the host name or to a known address of it."""
        if address is None or self._url is None:
            return self.url, None
        host = f"[{address}]" if ":" in address else address
        host_header = self._url.raw_host + (f":{self._url.port}" if self._url.explicit_port else "")
        return str(self._url.with_host(host.strip("[]"))), {"Host": host_header}

    async def _fallback_address(self) -> str | None:
        """Address to use when the host name did not resolve: the system resolver, else the last known one."""
        host = self._url.host if self._url is not None else None
        if not host or _is_ip_literal(host):
            return None
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
            addresses = [i[4][0] for i in infos]
            address = next((a for a in addresses if ":" not in a), addresses[0] if addresses else None)
            if address:
                return address
        except (OSError, socket.gaierror):
            pass
        return KNOWN_ADDRESSES.get(host)

    async def _remember_address(self) -> None:
        """Note the address the host name resolves to (at most every 10 minutes)."""
        host = self._url.host if self._url is not None else None
        if not host or _is_ip_literal(host) or time.monotonic() - self._address_checked < _ADDRESS_RECHECK:
            return
        self._address_checked = time.monotonic()
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except (OSError, socket.gaierror):
            return
        addresses = [i[4][0] for i in infos]
        address = next((a for a in addresses if ":" not in a), addresses[0] if addresses else None)
        if address and KNOWN_ADDRESSES.get(host) != address:
            KNOWN_ADDRESSES[host] = address
            for listener in list(ADDRESS_LISTENERS):
                try:
                    listener(host, address)
                except Exception:  # noqa: BLE001 - a listener must not break a request
                    _LOGGER.debug("Address listener failed", exc_info=True)

    async def _relogin_after_access_denied(self) -> bool:
        """Log in again after rpcd refused a call, at most once per interval.

        rpcd forgets all sessions when it is restarted (for example after a
        change to its ACL files or a firmware update), but the session still
        looks valid until its expiry time, so every call keeps failing with
        "Access denied". Returns True when a new session was created and the
        call should be repeated.
        """
        now = time.monotonic()
        if now - self._last_relogin < RELOGIN_MIN_INTERVAL:
            return False
        self._last_relogin = now
        async with self._connect_lock:
            _LOGGER.info(
                "rpcd refused a call with the current session; logging in again [session_id: %s]",
                _redact_session(self.session_id),
            )
            return await self.connect() is not None

    async def _batch_call(self, rpcs: list[PreparedCall]) -> list[tuple[str, dict | list | None | Exception]] | None:
        self._ensure_session()

        # NOTE: We intentionally do NOT append a session.list piggyback call here.
        # The session expiry is already known from the login response and is tracked
        # via self.session_expire. Reconnection is handled proactively in
        # _ensure_session_is_valid() before expiry. Appending session.list to every
        # batch call doubled the total rpcd RPC load, contributing to the known
        # rpcd memory leak (OpenWrt issue #20747).

        rpc_calls = []
        for rpc in rpcs:
            params: list[Any] = [self.session_id or API_DEF_SESSION_ID, rpc.subsystem]
            if rpc.rpc_method == API_RPC_CALL:
                if rpc.method:
                    params.append(rpc.method)

                if rpc.params:
                    params.append(rpc.params)
                else:
                    params.append({})
            rpc_call = {
                "jsonrpc": API_RPC_VERSION,
                "method": rpc.rpc_method,
                "params": params,
            }
            if rpc.id is not None:
                rpc_call["id"] = rpc.id
            rpc_calls.append(rpc_call)

        response = None
        retries_left = 5
        address = None
        while retries_left > 0:
            try:
                url, headers = self._target(address)
                extra = {"headers": headers} if headers else {}
                response = await self.session.post(
                    url=url,
                    **extra,
                    server_hostname=self.hostname,
                    data=json.dumps(rpc_calls),
                    timeout=self.timeout,
                    verify_ssl=self.verify,
                )
                if address is None:
                    if self._using_address:
                        _LOGGER.info("Name resolution for %s works again", self._url.host)
                        self._using_address = None
                    await self._remember_address()
                break
            except asyncio.CancelledError:
                # Task shutdown is a real cancellation: never swallow it.
                raise
            except (aiohttp.ClientConnectionError, asyncio.TimeoutError) as e:
                # Connection reset and request timeout are transient: retry
                # (adopted from Desmond-Dong/homeassistant-openwrt-ubus 74fb4a4).
                if address is None and isinstance(e, aiohttp.ClientConnectionError) and _is_name_resolution_error(e) and (address := await self._fallback_address()):
                    if self._using_address != address:
                        _LOGGER.warning(
                            "Name resolution for %s failed (%s); using its last known address until it works again",
                            self._url.host, e,
                        )
                        self._using_address = address
                    continue
                _LOGGER.warning("Connection error when calling API: %r", e)
                retries_left -= 1
                if retries_left == 0:
                    raise ConnectionError(f"Failed to connect to API after multiple attempts: {e!r}")
                else:
                    _LOGGER.debug("Retrying API call... (%d retries left)", retries_left)
                    await asyncio.sleep(5-retries_left)  # Brief pause before retrying
            except Exception as e:
                _LOGGER.error("Unexpected error when calling API: %r", e)
                raise ConnectionError(f"Unexpected error when calling API: {e!r}")

        if response.status != HTTP_STATUS_OK:
            return None

        responses = await response.json()

        if self.debug_api:
            _LOGGER.debug(
                'batch call: status="%s" response="%s"',
                response.status,
                responses,
            )

        # For batch calls, the response is an array of responses
        if isinstance(responses, list):
            results: list[tuple[str, dict | list | None | Exception]] = []
            for i, response in enumerate(responses):
                result_id = response.get("id", "")

                def _append_result(_result: dict | list | None | Exception):
                    results.append((result_id, _result))

                if API_ERROR in response:
                    subsystem = rpcs[i].subsystem
                    method = rpcs[i].method
                    error_message = response[API_ERROR].get(API_MESSAGE, "Unknown error")
                    error_code = response[API_ERROR].get("code", -1)

                    # Special handling for permission errors
                    if error_code == -32002 or "Access denied" in error_message:
                        _LOGGER.warning(
                            "Permission denied when calling %s.%s: %s (code: %d) [session_id: %s]",
                            subsystem,
                            method,
                            error_message,
                            error_code,
                            _redact_session(self.session_id),
                        )
                        _append_result(
                            SessionAccessDenied(
                                f"Permission denied for {subsystem}.{method}: {error_message} (code: {error_code})"
                            )
                        )
                    else:
                        # General error handling
                        _LOGGER.error(
                            "API call failed for %s.%s: %s (code: %d) [session_id: %s]",
                            subsystem,
                            method,
                            error_message,
                            error_code,
                            _redact_session(self.session_id),
                        )
                        _append_result(
                            ConnectionError(
                                f"API call failed for {subsystem}.{method}: {error_message} (code: {error_code})"
                            )
                        )
                else:
                    result = response[API_RESULT]
                    if rpcs[i].rpc_method == API_RPC_CALL:
                        if isinstance(result, list):
                            error_code = result[0]
                            error_msg = _get_error_message(error_code)
                            if len(result) == 2:
                                if error_code == UBUS_ERROR_SUCCESS:
                                    # Success - return the data
                                    _append_result(result[1])
                                else:
                                    # Error code - log with descriptive message and return None
                                    _append_result(
                                        RPCError(
                                            f"API call failed with error code {error_code} ({error_msg}): {result[1]}"
                                        )
                                    )
                            elif len(result) == 1:
                                if error_code == UBUS_ERROR_SUCCESS:
                                    # No data returned but success
                                    _append_result(None)
                                else:
                                    _append_result(
                                        RPCError(
                                            f"API call failed with error code {error_code} ({error_msg}): No error message"
                                        )
                                    )
                            else:
                                _append_result(ConnectionError(f"Unexpected API call result format: {result}"))
                        else:
                            _append_result(ConnectionError(f"Unexpected API call result format: {result}"))
                    else:
                        _append_result(result)
            # A call rpcd accepted resets its inactivity timer, so refresh our
            # local expiry tracking by the same amount as login. A batch that
            # rpcd refused as a whole proves nothing: the session may be gone.
            if self.session_id and not all(isinstance(result, SessionAccessDenied) for _, result in results):
                self.session_expire = time.time() + self._session_timeout

            return results
        else:
            raise ConnectionError(f"Unexpected API response format: {responses}")

    async def _api_call(
        self,
        rpc_method: str,
        subsystem: str | None = None,
        method: str | None = None,
        params: dict | None = None,
    ) -> dict | list | None:
        if self.debug_api:
            _LOGGER.debug(
                'api call: rpc_method="%s" subsystem="%s" method="%s" params="%s"',
                rpc_method,
                subsystem,
                method,
                params,
            )

        results = await self._batch_call(
            [
                PreparedCall(
                    rpc_method=rpc_method,
                    subsystem=subsystem,
                    method=method,
                    params=params,
                ),
            ]
        )
        if results is None:
            return None

        _, response = results[0]
        if isinstance(response, Exception):
            raise response

        return response

    def api_debugging(self, debug_api):
        """Enable/Disable API calls debugging."""
        self.debug_api = debug_api
        return self.debug_api

    def https_verify(self, verify):
        """Enable/Disable HTTPS verification."""
        self.verify = verify
        return self.verify

    async def connect(self):
        """Connect to OpenWrt ubus API."""
        # Destroy the existing session on rpcd before creating a new one to
        # avoid orphaned sessions accumulating in rpcd memory.
        if self.session_id is not None:
            try:
                await self._api_call(
                    API_RPC_CALL,
                    API_SUBSYS_SESSION,
                    API_SESSION_METHOD_DESTROY,
                )
            except Exception:
                pass  # Best-effort cleanup; ignore errors (session may already be gone)

        self.session_expire = 0
        self.session_id = None

        login = await self._api_call(
            API_RPC_CALL,
            API_SUBSYS_SESSION,
            API_SESSION_METHOD_LOGIN,
            {
                API_PARAM_USERNAME: self.username,
                API_PARAM_PASSWORD: self.password,
            },
        )
        if login and API_UBUS_RPC_SESSION in login:
            self.session_id = login[API_UBUS_RPC_SESSION]
            self._session_timeout = int(login[API_UBUS_RPC_SESSION_EXPIRES])
            self.session_expire = time.time() + self._session_timeout
        else:
            self.session_id = None

        return self.session_id

    async def close(self):
        """Close the aiohttp session if we created it internally."""
        if self.session and not self.session.closed and self._session_created_internally:
            await self.session.close()
            self.session = None
            self._session_created_internally = False
