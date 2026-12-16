"""Readable names for client devices and the config entry that owns them.

A client (a phone, a camera, ...) is seen by several routers at once: the router that
serves DHCP knows its name, the access point it is connected to knows its signal.
Home Assistant keeps a device in exactly one config entry, so one entry owns all client
devices; the entities of the other routers are created by that entry, which looks the
client up on every router.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable

from homeassistant.core import HomeAssistant

from .const import CONF_SELECT_ALL_STA, DEFAULT_SELECT_ALL_STA, DOMAIN

_MAC_RE = re.compile(r"^([0-9a-f]{2}[:\-_]?){5}[0-9a-f]{2}$", re.IGNORECASE)


def client_owner_entry_id(hass: HomeAssistant) -> str | None:
    """Return the config entry that owns the client devices.

    The router that tracks every client (select all stations) wins, then the oldest
    entry, so the choice is the same after every restart.
    """
    entries = [entry for entry in hass.config_entries.async_entries(DOMAIN) if not entry.disabled_by]
    if not entries:
        return None

    def _key(entry):
        select_all = entry.options.get(CONF_SELECT_ALL_STA, entry.data.get(CONF_SELECT_ALL_STA, DEFAULT_SELECT_ALL_STA))
        created = getattr(entry, "created_at", None)
        return (not select_all, created.timestamp() if created else 0.0, entry.entry_id)

    return min(entries, key=_key).entry_id


def is_meaningful_name(name: object, mac: str | None = None) -> bool:
    """Return whether a name says more than an address does."""
    if not name:
        return False
    text = str(name).strip()
    if text in ("", "*", "?", "Unknown", "unknown", "Unknown IP") or text.startswith("Device "):
        return False
    if mac and text.replace("-", ":").upper() == mac.upper():
        return False
    if _MAC_RE.match(text):
        return False
    try:
        ipaddress.ip_address(text.split("%")[0])
    except ValueError:
        return True
    return False


def short_name(name: str) -> str:
    """Drop a domain suffix ("camera.home" -> "camera")."""
    return name.split(".")[0] if "." in name else name


def dhcp_names(hass: HomeAssistant | None, mac: str) -> list[str]:
    """Names the routers' DHCP/ethers data knows for a MAC address."""
    if hass is None:
        return []
    names = []
    for key, manager in hass.data.get(DOMAIN, {}).items():
        if str(key).startswith("data_manager_"):
            known = (getattr(manager, "_mac2name_cache", None) or {}).get(mac.upper()) or {}
            if known.get("hostname"):
                names.append(known["hostname"])
    return names


def client_name(hass: HomeAssistant | None, mac: str, candidates: Iterable[object] = ()) -> str:
    """Readable name of a client: DHCP name from any router, else a hostname, else the MAC."""
    for name in [*dhcp_names(hass, mac), *candidates]:
        if is_meaningful_name(name, mac):
            return short_name(str(name))
    return mac.upper()
