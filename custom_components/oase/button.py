"""Local patch (Claude, 2026-12-01): manual rinse button for ProfiClear drum filters.

Sends RDM SET 0x802D with value 0x01 (a write-only PID: GET is NACKed with
0x0005). Verified 2026-12-01: drum turns, rinse counter 0x802E +1, motor
current ~2.4 A for ~35 s. An empty payload is ACKed but does nothing.
"""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from pyoase import OaseError, onet, rdm

from . import _filter
from .coordinator import OaseConfigEntry
from .entity import OaseDeviceEntity

_LOGGER = logging.getLogger(__name__)

PID_MANUAL_RINSE = 0x802D


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OaseConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        FilterRinseButton(coordinator, gateway.id, device.id)
        for gateway in coordinator.data.gateways
        for device in gateway.devices
        if device.id is not None and _filter.is_filter(device)
    )


class FilterRinseButton(OaseDeviceEntity, ButtonEntity):
    _attr_name = "Spülung starten"
    _attr_icon = "mdi:rotate-right"

    def __init__(self, coordinator, gateway_id: str, device_id: str) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._attr_unique_id = f"{device_id}_filter_manual_rinse"

    async def _send(self, number: int, data: bytes):
        frame = rdm.build_frame(
            rdm.Uid.for_device(number), rdm.CommandClass.SET_COMMAND, PID_MANUAL_RINSE, data
        )
        reply = await self.coordinator.client.async_send_onet(
            self._gateway_id, onet.encode_packet(rdm.RDM_REQUEST, frame)
        )
        return rdm.parse_frame(onet.parse_packet(reply).payload) if reply else None

    async def async_press(self) -> None:
        device = self.device
        if device is None or device.device_number is None:
            raise HomeAssistantError("Filter nicht gefunden")
        import time

        self.coordinator.rinse_tracker.manual_pressed[device.device_number] = time.time()
        try:
            resp = await self._send(device.device_number, b"\x01")
            if resp is None or resp.response_type != 0:
                _LOGGER.warning(
                    "ProfiClear manual rinse rejected: type=%s data=%s",
                    None if resp is None else hex(resp.response_type),
                    None if resp is None else resp.data.hex(),
                )
                raise HomeAssistantError("Filter hat den Spülbefehl abgelehnt")
        except OaseError as err:
            raise HomeAssistantError(f"Spülbefehl fehlgeschlagen: {err}") from err
        await self.coordinator.async_request_refresh()
