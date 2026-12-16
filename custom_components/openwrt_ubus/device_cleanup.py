"""One device per real device: move client entities to the owner entry, drop empty devices.

Before, every router created a device for each client it saw (the tracker on one router,
the kick button on the access point the client happened to be on), and a device for every
interface, mwan3 rule and the radios' hub. Client entities now all belong to the owner
entry (see ``naming.client_owner_entry_id``); interfaces and mwan3 belong to the router
device. This module moves the existing entities accordingly and removes the devices that
are left without entities.
"""

from __future__ import annotations

import logging
import re

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_MAC = r"(?:[0-9A-Fa-f]{2}[:_]){5}[0-9A-Fa-f]{2}"
# Unique ids of client entities with the uniqueid tracking method: they carry no host,
# so one entity serves the client on every router.
_CLIENT_UNIQUE_ID = re.compile(rf"^(?:{DOMAIN}_{_MAC}_kick|sensor_{_MAC}_.+|{_MAC})$")


def is_client_unique_id(unique_id: str) -> bool:
    """Return whether a unique id is that of a client entity (uniqueid tracking)."""
    return bool(_CLIENT_UNIQUE_ID.match(unique_id or ""))


def _mac_of(unique_id: str) -> str | None:
    match = re.search(_MAC, unique_id)
    return match.group(0).replace("_", ":").upper() if match else None


@callback
def async_move_client_entities(hass: HomeAssistant, owner_entry_id: str) -> int:
    """Move client entities of the other entries of this integration to the owner entry."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    domain_entries = {entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN)}
    moved = 0
    for entity in list(ent_reg.entities.values()):
        if (
            entity.platform != DOMAIN
            or entity.config_entry_id not in domain_entries
            or entity.config_entry_id == owner_entry_id
            or not is_client_unique_id(entity.unique_id)
        ):
            continue
        device_id = None
        if mac := _mac_of(entity.unique_id):
            device = dev_reg.async_get_device_by_identifier((DOMAIN, mac), owner_entry_id) or dev_reg.async_get_device_by_identifier(
                (DOMAIN, mac.lower()), owner_entry_id
            )
            device_id = device.id if device else None
        ent_reg.async_update_entity(entity.entity_id, config_entry_id=owner_entry_id, device_id=device_id)
        moved += 1
    if moved:
        _LOGGER.info("Moved %d client entities to the entry that owns the client devices", moved)
    return moved


@callback
def async_remove_empty_devices(hass: HomeAssistant) -> int:
    """Remove devices of this integration that have no entities left.

    The router device itself is kept even when empty, it is what the radios hang off.
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    removed = 0
    # Repeat: removing a device (e.g. a port) can leave its former parent (the old
    # interfaces hub) without children, which then goes in the next round.
    while True:
        removed_now = 0
        for entry in hass.config_entries.async_entries(DOMAIN):
            router = (DOMAIN, entry.data.get(CONF_HOST))
            for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
                if router in device.identifiers:
                    continue
                if er.async_entries_for_device(ent_reg, device.id, include_disabled_entities=True):
                    continue
                if any(child.via_device_id == device.id for child in dev_reg.devices.values()):
                    continue
                dev_reg.async_remove_device(device.id)
                removed_now += 1
        removed += removed_now
        if not removed_now:
            break
    if removed:
        _LOGGER.info("Removed %d devices of this integration that had no entities left", removed)
    return removed
