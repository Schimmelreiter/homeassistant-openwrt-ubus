"""Client for the OpenWrt ubus API."""
import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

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
        return await self._api_call(rpc_method, subsystem, method, params)

    async def batch_call(self, rpcs: list[PreparedCall]) -> list[tuple[str, dict | list | None | Exception]] | None:
        """Execute multiple API calls in a single batch request."""
        await self._ensure_session_is_valid()
        return await self._batch_call(rpcs)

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
        while retries_left > 0:
            try:
                response = await self.session.post(
                    url=self.url,
                    server_hostname=self.hostname,
                    data=json.dumps(rpc_calls),
                    timeout=self.timeout,
                    verify_ssl=self.verify,
                )
                break
            except aiohttp.ClientConnectionError as e:
                _LOGGER.warning("Connection error when calling API: %s", e)
                retries_left -= 1
                if retries_left == 0:
                    raise ConnectionError(f"Failed to connect to API after multiple attempts: {e}")
                else:
                    _LOGGER.debug("Retrying API call... (%d retries left)", retries_left)
                    await asyncio.sleep(5-retries_left)  # Brief pause before retrying
            except Exception as e:
                _LOGGER.error("Unexpected error when calling API: %s", e)
                raise ConnectionError(f"Unexpected error when calling API: {e}")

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
                            PermissionError(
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
            # Any successful batch call resets rpcd's inactivity timer, so
            # refresh our local expiry tracking by the same amount as login.
            if self.session_id:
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
