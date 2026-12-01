"""Local patch (Claude, 2026-12-01): OASE device error history from the cloud.

Uses ``GET /Device/{gatewayId}|{deviceNumber}/Errors`` (public OASE API v5.0,
"most recent device error history / Fehlerhistorie"). Each entry has errorId,
errorType (DeviceOffline, GatewayOffline, DeviceRdmError, BiOrbError),
createdAt, resolvedAt and hasBeenSeenAt. Read-only. Polled every 5 minutes,
only for devices on gateways that are enabled in HA.
"""

from __future__ import annotations

import logging
import time
from urllib.parse import quote

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.sensor import SensorEntity
from pyoase import OaseError

from .entity import OaseDeviceEntity

_LOGGER = logging.getLogger(__name__)

INTERVAL = 300  # seconds
KEEP = 10
_TYPES = {
    "DeviceOffline": "Gerät offline",
    "GatewayOffline": "Steuerbox offline",
    "DeviceRdmError": "Gerätefehler",
    "BiOrbError": "biOrb-Fehler",
}
# (deviceType, errorId) -> text as shown in the OASE app (confirmed by the owner)
ERROR_TEXTS: dict[tuple[str, int], str] = {
    ("GardenFilter", 1): "Err 11 Behälterdeckel angehoben",
    ("GardenFilter", 4): "Err 33 20 Reinigungen in Folge",
    ("GardenFilter", 16): "Err 55 Über 960 Spülungen in 48 Stunden",
    ("GardenFilter", 64): "Err 88 Pumpe fördert kein Wasser bzw. Wasserstand im Filter zu hoch",
}


def describe(err: dict, device_type: str | None = None) -> str:
    eid = err.get("errorId")
    text = ERROR_TEXTS.get((device_type, eid)) if isinstance(eid, int) else None
    kind = _TYPES.get(err.get("errorType"), err.get("errorType") or "Fehler")
    return text or f"{kind} {eid}"


async def async_poll(coordinator, inventory) -> None:
    """Fetch error history for own devices, at most every INTERVAL seconds."""
    now = time.monotonic()
    if now - coordinator.errors_polled_at < INTERVAL:
        return
    coordinator.errors_polled_at = now
    for gateway in inventory.gateways:
        if not coordinator.gateway_enabled(gateway.id):
            continue
        for device in gateway.devices:
            if device.device_number is None:
                continue
            candidates = []
            if device.id:
                # note: the API answers HTTP 500 when "take" is passed, so it is not used
                candidates += [(quote(device.id, safe=""), None)]
            gw_num = quote(f"{gateway.id}|{device.device_number}", safe="")
            candidates += [(gw_num, None)]
            if coordinator.errors_variant is not None:
                candidates = [candidates[coordinator.errors_variant]] if coordinator.errors_variant < len(candidates) else candidates
            data = None
            for idx, (dev_id, params) in enumerate(candidates):
                try:
                    data = await coordinator.client._request("GET", f"/Device/{dev_id}/Errors", params=params)
                except OaseError as err:
                    _LOGGER.debug("errors for %s variant %s failed: %s", device.device_number, idx, str(err)[:160])
                    continue
                if coordinator.errors_variant is None:
                    coordinator.errors_variant = idx
                    _LOGGER.debug("errors: variant %s works", idx)
                break
            if data is None:
                continue
            items = data if isinstance(data, list) else (data or {}).get("items") or []
            items = sorted(items, key=lambda e: e.get("createdAt") or "", reverse=True)[:KEEP]
            if items != coordinator.device_errors.get(device.device_number):
                _LOGGER.info("OASE errors %s: %s", device.device_number, items)
            coordinator.device_errors[device.device_number] = items


def entities_for(coordinator, platform: str) -> list:
    out: list = []
    for gateway in coordinator.data.gateways:
        if not coordinator.gateway_enabled(gateway.id):
            continue
        for device in gateway.devices:
            if device.id is None or device.device_number is None:
                continue
            if platform == "sensor":
                out.append(LastErrorSensor(coordinator, gateway.id, device.id))
            elif platform == "binary_sensor":
                out.append(ErrorActiveSensor(coordinator, gateway.id, device.id))
    return out


class _ErrEntity(OaseDeviceEntity):
    @property
    def _dtype(self) -> str | None:
        device = self.device
        return device.device_type if device else None

    @property
    def _items(self) -> list[dict] | None:
        device = self.device
        if device is None:
            return None
        return self.coordinator.device_errors.get(device.device_number)

    @property
    def available(self) -> bool:
        return super().available and self._items is not None


class LastErrorSensor(_ErrEntity, SensorEntity):
    _attr_name = "Letzter Fehler"
    _attr_icon = "mdi:alert-circle-outline"

    def __init__(self, coordinator, gateway_id, device_id) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._attr_unique_id = f"{device_id}_last_error"

    @property
    def native_value(self):
        items = self._items
        if not items:
            return "Keine Fehler"
        return describe(items[0], self._dtype)[:255]

    @property
    def extra_state_attributes(self):
        items = self._items or []
        return {
            "fehler": [
                {
                    "text": describe(e, self._dtype),
                    "fehlernummer": e.get("errorId"),
                    "art": e.get("errorType"),
                    "aufgetreten": e.get("createdAt"),
                    "behoben": e.get("resolvedAt"),
                    "gesehen": e.get("hasBeenSeenAt"),
                }
                for e in items
            ]
        }


class ErrorActiveSensor(_ErrEntity, BinarySensorEntity):
    _attr_name = "Fehler aktiv"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator, gateway_id, device_id) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._attr_unique_id = f"{device_id}_error_active"

    @property
    def is_on(self):
        items = self._items
        if items is None:
            return None
        return any(not e.get("resolvedAt") for e in items)

    @property
    def extra_state_attributes(self):
        return {"offene_fehler": [describe(e, self._dtype) for e in (self._items or []) if not e.get("resolvedAt")]}
