"""The ubus component for OpenWrt."""

from __future__ import annotations

import logging
import re

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_USERNAME,
    CONF_IP_ADDRESS,
    CONF_VERIFY_SSL,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.start import async_at_started
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .Ubus import interface as ubus_interface
from .device_cleanup import async_move_client_entities, async_remove_empty_devices
from .naming import client_owner_entry_id
from .Ubus.const import API_DEF_TIMEOUT
from .const import (
    CONF_DHCP_SOFTWARE,
    CONF_WIRELESS_SOFTWARE,
    CONF_USE_HTTPS,
    CONF_PORT,
    CONF_ENDPOINT,
    CONF_ENABLE_QMODEM_SENSORS,
    CONF_ENABLE_STA_SENSORS,
    CONF_ENABLE_SYSTEM_SENSORS,
    CONF_ENABLE_AP_SENSORS,
    CONF_ENABLE_ETH_SENSORS,
    CONF_ENABLE_MWAN3_SENSORS,
    CONF_ENABLE_NLBWMON_SENSORS,
    CONF_ENABLE_SERVICE_CONTROLS,
    CONF_SELECTED_SERVICES,
    DEFAULT_DHCP_SOFTWARE,
    DEFAULT_WIRELESS_SOFTWARE,
    DEFAULT_ENABLE_QMODEM_SENSORS,
    DEFAULT_ENABLE_STA_SENSORS,
    DEFAULT_ENABLE_SYSTEM_SENSORS,
    DEFAULT_ENABLE_AP_SENSORS,
    DEFAULT_ENABLE_ETH_SENSORS,
    DEFAULT_ENABLE_MWAN3_SENSORS,
    DEFAULT_ENABLE_SERVICE_CONTROLS,
    DEFAULT_SELECTED_SERVICES,
    DEFAULT_USE_HTTPS,
    DEFAULT_ENDPOINT,
    DHCP_SOFTWARES,
    DOMAIN,
    PLATFORMS,
    WIRELESS_SOFTWARES,
    build_ubus_url,
)
from .extended_ubus import ExtendedUbus
from .shared_data_manager import SharedUbusDataManager

_LOGGER = logging.getLogger(__name__)

_UCI_NAME_RE = re.compile(r'^[a-zA-Z0-9_@.\[\]-]+$')


def _validate_uci_name(value: str, field: str) -> None:
    """Raise ValueError if value contains characters not valid in UCI names."""
    if not _UCI_NAME_RE.match(value):
        raise ValueError(f"Invalid UCI {field}: {value!r}")


def _get_data_manager_for_call(hass, call_data: dict):
    """Return the correct SharedUbusDataManager for a service call.

    Uses the optional 'host' field from call data to find the right router.
    If 'host' is omitted and only one router is configured, returns that one.
    If 'host' is omitted and multiple routers are configured, logs an error
    and returns None.
    """
    host = call_data.get("host")
    managers = {
        k: v for k, v in hass.data[DOMAIN].items()
        if k.startswith("data_manager_")
    }
    if not managers:
        _LOGGER.error("openwrt_ubus: No routers configured")
        return None
    if host:
        for mgr in managers.values():
            if mgr.entry.data[CONF_HOST] == host:
                return mgr
        known = [m.entry.data[CONF_HOST] for m in managers.values()]
        _LOGGER.error(
            "openwrt_ubus: No router with host '%s'. Configured hosts: %s",
            host,
            known,
        )
        return None
    if len(managers) > 1:
        known = [m.entry.data[CONF_HOST] for m in managers.values()]
        _LOGGER.error(
            "openwrt_ubus: Multiple routers configured (%s). "
            "Specify 'host' field in service call to target a specific router.",
            known,
        )
        return None
    return next(iter(managers.values()))


CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Required(CONF_HOST): cv.string,
                vol.Optional(CONF_IP_ADDRESS): cv.string,
                vol.Optional(CONF_VERIFY_SSL, default=False): cv.boolean,
                vol.Required(CONF_USERNAME): cv.string,
                vol.Required(CONF_PASSWORD): cv.string,
                vol.Optional(CONF_WIRELESS_SOFTWARE, default=DEFAULT_WIRELESS_SOFTWARE): vol.In(WIRELESS_SOFTWARES),
                vol.Optional(CONF_DHCP_SOFTWARE, default=DEFAULT_DHCP_SOFTWARE): vol.In(DHCP_SOFTWARES),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


def _coordinator_entry_id(coordinator) -> str | None:
    """Return the config entry ID associated with a coordinator, if available."""
    data_manager = getattr(coordinator, "data_manager", None)
    entry = getattr(data_manager, "entry", None)
    return getattr(entry, "entry_id", None)


def _iter_refreshable_coordinators(hass: HomeAssistant, entry_id: str | None = None) -> list:
    """Return unique coordinators that can be manually refreshed."""
    domain_data = hass.data.get(DOMAIN, {})
    coordinators = []
    seen = set()

    for key, value in domain_data.items():
        if key != "coordinators" and not key.endswith("_coordinators"):
            continue

        if isinstance(value, dict):
            candidates = value.values()
        elif isinstance(value, (list, tuple, set)):
            candidates = value
        else:
            candidates = (value,)

        for coordinator in candidates:
            if not hasattr(coordinator, "async_request_refresh"):
                continue
            if entry_id is not None and _coordinator_entry_id(coordinator) != entry_id:
                continue
            coordinator_id = id(coordinator)
            if coordinator_id in seen:
                continue
            seen.add(coordinator_id)
            coordinators.append(coordinator)

    return coordinators


async def _async_refresh_coordinators(hass: HomeAssistant, entry_id: str | None = None) -> int:
    """Refresh known update coordinators and return the number refreshed."""
    coordinators = _iter_refreshable_coordinators(hass, entry_id)
    for coordinator in coordinators:
        await coordinator.async_request_refresh()
    return len(coordinators)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the openwrt ubus component."""
    if DOMAIN not in config:
        return True

    hass.data.setdefault(DOMAIN, {})

    # Store the configuration for the device tracker
    hass.data[DOMAIN]["config"] = config[DOMAIN]

    return True


async def _async_load_known_addresses(hass: HomeAssistant) -> None:
    """Load the last known router addresses and keep them saved (once per Home Assistant run).

    They let the integration reach a router or AP by its last address while its
    host name does not resolve, for example after Home Assistant's DNS plugin lost
    the router as upstream and answers NXDOMAIN for local names.
    """
    if hass.data[DOMAIN].get("known_addresses_store") is not None:
        return
    store: Store[dict[str, str]] = Store(hass, 1, f"{DOMAIN}.known_addresses")
    hass.data[DOMAIN]["known_addresses_store"] = store
    stored = await store.async_load() or {}
    for host, address in stored.items():
        ubus_interface.KNOWN_ADDRESSES.setdefault(host, address)

    def _learned(host: str, address: str) -> None:
        hass.loop.call_soon_threadsafe(
            store.async_delay_save, lambda: dict(ubus_interface.KNOWN_ADDRESSES), 10
        )

    ubus_interface.ADDRESS_LISTENERS.append(_learned)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up openwrt ubus from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    await _async_load_known_addresses(hass)

    # Backward compatibility: preserve pre-toggle behavior for legacy entries.
    # New entries get an explicit value from config flow (default off).
    if CONF_ENABLE_NLBWMON_SENSORS not in entry.data:
        new_data = dict(entry.data)
        new_data[CONF_ENABLE_NLBWMON_SENSORS] = True
        hass.config_entries.async_update_entry(entry, data=new_data)
        entry = hass.config_entries.async_get_entry(entry.entry_id)
        if entry is None:
            raise ConfigEntryNotReady("Failed to reload config entry data for nlbwmon migration")

    # Test connection before setting up platforms
    hostname = entry.data[CONF_HOST]
    try:
        ip = entry.data.get(CONF_IP_ADDRESS, None)
        use_https = entry.data.get(CONF_USE_HTTPS, DEFAULT_USE_HTTPS)
        port = entry.data.get(CONF_PORT)
        endpoint = entry.data.get(CONF_ENDPOINT, DEFAULT_ENDPOINT)
        url = build_ubus_url(hostname, use_https, ip, port, endpoint)
        session = async_get_clientsession(hass, verify_ssl=entry.data.get(CONF_VERIFY_SSL, False))
        ubus = ExtendedUbus(
            url,
            hostname,
            entry.data[CONF_USERNAME],
            entry.data[CONF_PASSWORD],
            session=session,
            timeout=API_DEF_TIMEOUT,
            verify=entry.data.get(CONF_VERIFY_SSL, False),
        )

        # Test connection
        session_id = await ubus.connect()
        if session_id is None:
            raise ConfigEntryNotReady(f"Failed to connect to OpenWrt device at {hostname}")

        import asyncio

        async def _check_availability(check_name: str, create_coro) -> bool:
            """Run an availability check with retries for resilience during startup bursts."""
            for attempt in range(1, 4):
                try:
                    result = await create_coro()
                    # list_mwan3 etc can return empty lists/dicts if not supported gracefully
                    if result:
                        _LOGGER.debug("%s availability check: True", check_name)
                        return True
                    _LOGGER.debug("%s availability check returned empty (attempt %d/3)", check_name, attempt)
                    if attempt < 3:
                        await asyncio.sleep(2)
                except Exception as exc:
                    err_str = str(exc)
                    # Don't retry permission errors
                    if "Access denied" in err_str or type(exc).__name__ in ("PermissionError",):
                        _LOGGER.debug("%s check failed (Permission Denied): %s", check_name, exc)
                        return False
                    
                    _LOGGER.debug("%s check failed (attempt %d/3): %s", check_name, attempt, exc)
                    if attempt < 3:
                        await asyncio.sleep(2)
            
            return False

        # Check for modem_ctrl availability and store the result
        modem_ctrl_available = await _check_availability(
            "Modem_ctrl", lambda: ubus.list_modem_ctrl()
        )

        # Check for mwan3 availability and store the result
        mwan3_available = await _check_availability(
            "MWAN3", lambda: ubus.list_mwan3()
        )

        # Check for nlbwmon availability/permission and store the result
        nlbwmon_available = await _check_availability(
            "nlbwmon", lambda: ubus.file_exec("/usr/sbin/nlbw", ["-h"])
        )
        # Check for vnstat availability/permission and store the result
        vnstat_available = await _check_availability(
            "vnstat", lambda: ubus.file_exec("/usr/bin/vnstat", ["--version"])
        )
        hass.data[DOMAIN].setdefault("availability", {})[entry.entry_id] = {
            "vnstat": vnstat_available,
            "modem_ctrl": modem_ctrl_available,
            "mwan3": mwan3_available,
            "nlbwmon": nlbwmon_available,
        }

        # Close the test connection — logout first to destroy the rpcd session,
        # otherwise the session lingers until rpcd's own 300 s GC runs.
        await ubus.logout()
        await ubus.close()

        # Create shared data manager
        data_manager = SharedUbusDataManager(hass, entry)
        hass.data[DOMAIN][f"data_manager_{entry.entry_id}"] = data_manager
        # Register services once per integration domain
        if not hass.data[DOMAIN].get("uci_services_registered"):
            hass.data[DOMAIN]["uci_services_registered"] = True

            async def async_handle_scan_devices(call):
                """Handle openwrt_ubus.scan_devices service."""
                entry_id = call.data.get("entry_id")
                refreshed_count = await _async_refresh_coordinators(hass, entry_id)
                if entry_id and refreshed_count == 0:
                    _LOGGER.warning("No refreshable OpenWrt coordinators found for entry_id %s", entry_id)
                else:
                    _LOGGER.debug("Refreshed %d OpenWrt coordinators", refreshed_count)

            async def async_handle_uci_get(call):
                """Handle openwrt_ubus.uci_get service."""
                config = call.data["config"]
                section = call.data.get("section")
                option = call.data.get("option")
                target_entity_id = call.data.get("target_entity_id")

                try:
                    _validate_uci_name(config, "config")
                    if section is not None:
                        _validate_uci_name(section, "section")
                    if option is not None:
                        _validate_uci_name(option, "option")
                except ValueError as exc:
                    _LOGGER.error("Rejected uci_get: %s", exc)
                    return

                shared_manager = _get_data_manager_for_call(hass, call.data)
                if shared_manager is None:
                    return

                # Use the data manager to obtain a connected ExtendedUbus client
                client = await shared_manager._get_ubus_client()  # type: ignore[attr-defined]

                # Call UCI get
                result = await client.uci_get_option(config, section, option)
                _LOGGER.debug("UCI get %s/%s/%s -> %s", config, section, option, result)

                # Try to extract the value from ubus result structure:
                # {"result": [0, {"values": {"enabled": "1", ...}}]}
                value = None
                try:
                    res_list = result.get("result", [])
                    if len(res_list) >= 2:
                        values_dict = res_list[1].get("values", {})
                        if option is not None:
                            value = values_dict.get(option)
                        elif values_dict:
                            # if no option specified, grab first value
                            value = next(iter(values_dict.values()))
                except Exception as exc:
                    _LOGGER.warning("Failed to parse UCI get result: %s", exc)

                if target_entity_id and value is not None:
                    _LOGGER.debug(
                        "Setting state of %s to %r from UCI %s/%s/%s",
                        target_entity_id,
                        value,
                        config,
                        section,
                        option,
                    )
                    # This creates or updates the entity state in HA
                    hass.states.async_set(target_entity_id, value)
                elif target_entity_id:
                    _LOGGER.warning(
                        "UCI get for %s/%s/%s returned no value; not updating %s",
                        config,
                        section,
                        option,
                        target_entity_id,
                    )

            async def async_handle_uci_network_interface(call):
                """Handle openwrt_ubus.uci_call service."""
                section = call.data["section"]
                option = call.data["option"]

                shared_manager = _get_data_manager_for_call(hass, call.data)
                if shared_manager is None:
                    return

                # Use the data manager to obtain a connected ExtendedUbus client
                client = await shared_manager._get_ubus_client()  # type: ignore[attr-defined]

                # Call UCI uci_network_interface
                result = await client.uci_network_interface(section, option)
                _LOGGER.debug("UBUS call %s %s", section, option)

            async def async_handle_uci_set_commit(call):
                """Handle openwrt_ubus.uci_set_commit service."""
                config = call.data["config"]
                section = call.data["section"]
                option = call.data["option"]
                value = call.data["value"]
                services_to_restart = call.data.get("service")

                try:
                    _validate_uci_name(config, "config")
                    _validate_uci_name(section, "section")
                    _validate_uci_name(option, "option")
                except ValueError as exc:
                    _LOGGER.error("Rejected uci_set_commit: %s", exc)
                    return
                if any(c in value for c in ('\x00', '\n', '\r')):
                    _LOGGER.error("Rejected uci_set_commit: value contains control characters")
                    return

                shared_manager = _get_data_manager_for_call(hass, call.data)
                if shared_manager is None:
                    return

                client = await shared_manager._get_ubus_client()  # type: ignore[attr-defined]

                # Set and commit the UCI value
                await client.uci_set_option(config, section, option, value)
                await client.uci_commit_config(config)
                _LOGGER.debug("UCI set+commit %s/%s %s=%r", config, section, option, value)

                # Restart services if specified
                if services_to_restart:
                    # Handle both string and list inputs
                    service_list = (
                        services_to_restart if isinstance(services_to_restart, list) else [services_to_restart]
                    )
                    for service_name in service_list:
                        try:
                            result = await client.service_action(service_name, "restart")
                            _LOGGER.info(
                                "Restarted service %s after UCI change: %s",
                                service_name,
                                result,
                            )
                        except Exception as exc:
                            _LOGGER.warning("Failed to restart service %s: %s", service_name, exc)

            hass.services.async_register(
                DOMAIN,
                "scan_devices",
                async_handle_scan_devices,
            )

            hass.services.async_register(
                DOMAIN,
                "uci_get",
                async_handle_uci_get,
            )

            hass.services.async_register(
                DOMAIN,
                "uci_set_commit",
                async_handle_uci_set_commit,
            )

            hass.services.async_register(
                DOMAIN,
                "uci_network_interface",
                async_handle_uci_network_interface,
            )

    except Exception as exc:
        raise ConfigEntryNotReady(f"Failed to connect to OpenWrt device at {hostname}: {exc}") from exc

    # Store the config entry data as a mutable dict
    hass.data[DOMAIN][f"entry_data_{entry.entry_id}"] = dict(entry.data)

    # One device per real device: the owner entry holds every client entity
    if client_owner_entry_id(hass) == entry.entry_id:
        async_move_client_entities(hass, entry.entry_id)

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Devices left empty by the move are removed once every router had time to
    # register its entities on the new devices.
    if not hass.data[DOMAIN].get("empty_device_cleanup_scheduled"):
        hass.data[DOMAIN]["empty_device_cleanup_scheduled"] = True

        @callback
        def _remove_empty_devices(_now) -> None:
            async_remove_empty_devices(hass)

        @callback
        def _cleanup_later(_hass: HomeAssistant) -> None:
            # A @callback: a plain lambda would run in a worker thread, where the
            # device registry must not be changed.
            async_call_later(hass, 180, _remove_empty_devices)

        async_at_started(hass, _cleanup_later)

    # Clean up devices for disabled sensors after setting up platforms
    # This ensures devices exist before we try to clean them up
    await _cleanup_disabled_sensor_devices(hass, entry)

    return True


async def _cleanup_disabled_sensor_devices(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up devices for disabled sensor types."""
    device_registry = dr.async_get(hass)
    host = entry.data[CONF_HOST]

    _LOGGER.debug("Starting device cleanup for host: %s", host)

    # Check if system sensors are disabled
    system_enabled = entry.options.get(
        CONF_ENABLE_SYSTEM_SENSORS,
        entry.data.get(CONF_ENABLE_SYSTEM_SENSORS, DEFAULT_ENABLE_SYSTEM_SENSORS),
    )

    # Check if QModem sensors are disabled
    qmodem_enabled = entry.options.get(
        CONF_ENABLE_QMODEM_SENSORS,
        entry.data.get(CONF_ENABLE_QMODEM_SENSORS, DEFAULT_ENABLE_QMODEM_SENSORS),
    )

    # Check if STA sensors are disabled
    sta_enabled = entry.options.get(
        CONF_ENABLE_STA_SENSORS,
        entry.data.get(CONF_ENABLE_STA_SENSORS, DEFAULT_ENABLE_STA_SENSORS),
    )

    # Check if AP sensors are disabled
    ap_enabled = entry.options.get(
        CONF_ENABLE_AP_SENSORS,
        entry.data.get(CONF_ENABLE_AP_SENSORS, DEFAULT_ENABLE_AP_SENSORS),
    )

    # Check if eth sensors are disabled
    eth_enabled = entry.options.get(
        CONF_ENABLE_ETH_SENSORS,
        entry.data.get(CONF_ENABLE_ETH_SENSORS, DEFAULT_ENABLE_ETH_SENSORS),
    )

    # Check if MWAN3 sensors are disabled
    mwan3_enabled = entry.options.get(
        CONF_ENABLE_MWAN3_SENSORS,
        entry.data.get(CONF_ENABLE_MWAN3_SENSORS, DEFAULT_ENABLE_MWAN3_SENSORS),
    )

    _LOGGER.debug(
        "Sensor states - System: %s, QModem: %s, STA: %s, AP: %s, ETH: %s, MWAN3: %s",
        system_enabled,
        qmodem_enabled,
        sta_enabled,
        ap_enabled,
        eth_enabled,
        mwan3_enabled,
    )

    # List all current devices for debugging
    entry_devices = dr.async_entries_for_config_entry(device_registry, entry.entry_id)
    all_devices = [
        device
        for device in entry_devices
        if any(identifier[0] == DOMAIN for identifier in device.identifiers)
    ]
    _LOGGER.debug(
        "Current devices in registry: %s",
        [list(device.identifiers) for device in all_devices],
    )

    # If system sensors are disabled, remove the main router device
    # (this will also remove any via_device dependencies like QModem and STA devices)
    if not system_enabled:
        main_device = device_registry.async_get_device_by_identifier((DOMAIN, host), entry.entry_id)
        if main_device:
            _LOGGER.info("Removing main router device %s (system sensors disabled)", host)
            device_registry.async_remove_device(main_device.id)
        else:
            _LOGGER.debug("Main router device not found for removal: %s", host)
    else:
        # If system sensors are enabled but QModem sensors are disabled,
        # only remove the QModem device
        if not qmodem_enabled:
            qmodem_identifier = (DOMAIN, f"{host}_qmodem")
            qmodem_device = device_registry.async_get_device_by_identifier(qmodem_identifier, entry.entry_id)
            if qmodem_device:
                _LOGGER.info(
                    "Removing QModem device %s (QModem sensors disabled)",
                    f"{host}_qmodem",
                )
                device_registry.async_remove_device(qmodem_device.id)
            else:
                _LOGGER.debug("QModem device not found for removal: %s", f"{host}_qmodem")
                # Check if device exists with different identifier pattern
                for device in entry_devices:
                    for identifier in device.identifiers:
                        if identifier[0] == DOMAIN and "_qmodem" in str(identifier[1]):
                            _LOGGER.debug("Found QModem-like device: %s", identifier)

        # If STA sensors are disabled, remove all STA devices (devices with via_device pointing to main router)
        if not sta_enabled:
            removed_count = 0
            # Find all devices that have via_device pointing to the main router
            for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
                if device.via_device_id:
                    via_device = device_registry.async_get(device.via_device_id)
                    if via_device and (DOMAIN, host) in via_device.identifiers:
                        # This device is connected via the main router, check if it's a STA device
                        for identifier in device.identifiers:
                            if (
                                identifier[0] == DOMAIN
                                and identifier[1] != host
                                and identifier[1] != f"{host}_qmodem"
                                and identifier[1] != f"{host}_eth"
                                and identifier[1] != f"{host}_mwan3"
                                and identifier[1] != f"{host}_ap"
                            ):
                                # This is a STA device (not the main router, QModem, AP device, network interface or MWAN device)
                                _LOGGER.info(
                                    "Removing STA device %s (STA sensors disabled)",
                                    identifier[1],
                                )
                                device_registry.async_remove_device(device.id)
                                removed_count += 1
                                break
            _LOGGER.debug("Removed %d STA devices", removed_count)

        sensors = [
            ("AP", ap_enabled, f"{host}_ap"),
            ("ETH", eth_enabled, f"{host}_eth"),
            ("MWAN3", mwan3_enabled, f"{host}_mwan3"),
        ]
        for name, enabled, main_id in sensors:
            if enabled:
                continue
            main_device = device_registry.async_get_device_by_identifier((DOMAIN, main_id), entry.entry_id)
            if not main_device:
                continue
            removed_count = 0
            for device in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
                if device.via_device_id == main_device.id:
                    device_registry.async_remove_device(device.id)
                    removed_count += 1

            _LOGGER.info("Removing %s devices", name)
            device_registry.async_remove_device(main_device.id)
            _LOGGER.debug("Removed %d %s devices", removed_count, name)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        # Clean up shared data manager
        data_manager_key = f"data_manager_{entry.entry_id}"
        if DOMAIN in hass.data and data_manager_key in hass.data[DOMAIN]:
            data_manager: SharedUbusDataManager = hass.data[DOMAIN][data_manager_key]
            try:
                await data_manager.logout()
                await data_manager.close()
            except Exception as exc:
                _LOGGER.debug("Error closing data manager: %s", exc)
            hass.data[DOMAIN].pop(data_manager_key, None)

        # Clean up coordinators
        if DOMAIN in hass.data and "coordinators" in hass.data[DOMAIN]:
            coordinators = hass.data[DOMAIN]["coordinators"]
            for coordinator in coordinators:
                if hasattr(coordinator, "async_shutdown"):
                    try:
                        await coordinator.async_shutdown()
                    except Exception as exc:
                        _LOGGER.debug("Error shutting down coordinator: %s", exc)
            # Clear the coordinators list
            hass.data[DOMAIN]["coordinators"] = []

        # Clean up entry-specific data
        hass.data[DOMAIN].pop(f"entry_data_{entry.entry_id}", None)

        # Clean up device kick coordinators
        if "device_kick_coordinators" in hass.data[DOMAIN]:
            hass.data[DOMAIN]["device_kick_coordinators"].pop(entry.entry_id, None)

        # Forget this router for cross-router lookups, so a reload does not keep
        # searching its old coordinator, and let another router take over the
        # kick buttons this entry provided.
        hass.data[DOMAIN].get("tracker_coordinators", {}).pop(entry.entry_id, None)
        live_kick_buttons = hass.data[DOMAIN].get("live_kick_buttons", {})
        for button_id in [b for b, owner in live_kick_buttons.items() if owner == entry.entry_id]:
            live_kick_buttons.pop(button_id)

        # Clean up entry-specific availability data
        availability = hass.data[DOMAIN].get("availability")
        if isinstance(availability, dict):
            availability.pop(entry.entry_id, None)
            if not availability:
                hass.data[DOMAIN].pop("availability", None)

    return unload_ok


async def async_remove_config_entry_device(_: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry) -> bool:
    """Handle device removal."""
    host = entry.data[CONF_HOST]
    for identifier in device_entry.identifiers:
        unique_id = str(identifier[1])
        if str(identifier[0]) == DOMAIN and not (
            unique_id == host or "_ap_" in unique_id or unique_id.endswith("_qmodem")
        ):
            return True
    return False
