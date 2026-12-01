"""Switch platform for OASE FM-Master on/off sockets."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from pyoase import OaseError, OaseGatewayOfflineError, OaseResponseError, onet, rdm

from .const import DOMAIN
from .coordinator import SFC_OFF, SFC_ON, SFC_PID, OaseConfigEntry, OaseDataUpdateCoordinator
from .entity import OaseDeviceEntity, OaseGatewayEntity

_LOGGER = logging.getLogger(__name__)

# Local patch (2026-12-01): PID 0x1010 is RDM POWER_STATE. Some pumps on an
# EGC Controller Cloud (e.g. AquaMax Eco Titanium 31.000) NACK FULL_OFF (0x00)
# with DATA_OUT_OF_RANGE; they accept STANDBY (0x02). Upstream issue #3.
_POWER_STATE_STANDBY = 0x02
# Local patch (2026-12-01): captured from the OASE app on a Titanium 31.000.
# The app does not use POWER_STATE at all: it switches the pump via PID 0x8038
# (operating mode) - off = 0x00, on = previous mode (0x19 SFC off / 0xA5 SFC on).
# POWER_STATE stays 0xFF and the power level (0x8039) is kept.
_MODE_OFF = 0x00


def _mode_pump(coordinator, number) -> bool:
    """True when the pump is switched via PID 0x8038 (pumps with SFC)."""
    return coordinator.sfc_raw.get(number) is not None


def _restore_mode(coordinator, device) -> int:
    """Mode byte to write when switching on (last live value, else cloud fcStatus)."""
    last = coordinator.sfc_last_on.get(device.device_number)
    if last in (SFC_ON, SFC_OFF):
        return last
    fc = (device.pump_state.fc_status or "").lower() if device.pump_state else ""
    return SFC_ON if fc == "sfcon" else SFC_OFF

# (socket index 1-3, translation key, O-Net socket channel)
_SOCKETS: tuple[tuple[int, str, onet.Socket], ...] = (
    (1, "socket_1", onet.Socket.SOCKET_1),
    (2, "socket_2", onet.Socket.SOCKET_2),
    (3, "socket_3", onet.Socket.SOCKET_3),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OaseConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up OASE socket switches for each gateway that exposes sockets."""
    coordinator = entry.runtime_data.coordinator
    entities: list[SwitchEntity] = []
    for gateway in coordinator.data.gateways:
        if gateway.sockets is not None:
            entities.extend(
                OaseSocketSwitch(coordinator, gateway.id, index, translation_key, socket)
                for index, translation_key, socket in _SOCKETS
            )
        # An EGC device (pump) has its own on/off, independent of its outlet.
        entities.extend(
            OaseDeviceSwitch(coordinator, gateway.id, device.id)
            for device in gateway.devices
            if device.id is not None and device.device_number is not None and device.can_switch
        )
        # Local patch: SFC switch for pumps that report SfcOn/SfcOff.
        entities.extend(
            OaseSfcSwitch(coordinator, gateway.id, device.id)
            for device in gateway.devices
            if device.id is not None
            and device.device_number is not None
            and device.pump_state is not None
            and (device.pump_state.fc_status or "").lower().startswith("sfc")
        )
    async_add_entities(entities)


class OaseSocketSwitch(OaseGatewayEntity, SwitchEntity):
    """A single switchable outlet (socket 1-3) on an FM-Master."""

    _attr_device_class = SwitchDeviceClass.OUTLET

    def __init__(
        self,
        coordinator: OaseDataUpdateCoordinator,
        gateway_id: str,
        index: int,
        translation_key: str,
        socket: onet.Socket,
    ) -> None:
        """Initialise the socket switch."""
        super().__init__(coordinator, gateway_id)
        self._index = index
        self._socket = socket
        self._attr_translation_key = translation_key
        self._attr_unique_id = f"{gateway_id}_socket{index}"

    @property
    def is_on(self) -> bool | None:
        """Return whether this socket is currently on."""
        gateway = self.gateway
        if gateway is None or gateway.sockets is None:
            return None
        return bool(getattr(gateway.sockets, f"socket{self._index}"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the socket on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the socket off."""
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        try:
            await self.coordinator.client.async_set_socket(self._gateway_id, self._socket, on)
        except OaseGatewayOfflineError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="gateway_offline"
            ) from err
        except OaseError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from err
        self.coordinator.apply_socket_update(self._gateway_id, **{f"socket{self._index}": on})
        await self.coordinator.async_request_refresh()


class OaseDeviceSwitch(OaseDeviceEntity, SwitchEntity):
    """The on/off state of an EGC device (e.g. an AquaMax pump).

    This is the device's own switch — the one the OASE app shows — driven over RDM,
    and is independent of the outlet supplying it: a pump switched off here stays off
    even when its socket has power.
    """

    _attr_translation_key = "device_on"

    def __init__(
        self,
        coordinator: OaseDataUpdateCoordinator,
        gateway_id: str,
        device_id: str,
    ) -> None:
        """Initialise the EGC device switch."""
        super().__init__(coordinator, gateway_id, device_id)
        self._attr_unique_id = f"{device_id}_device_on"

    @property
    def is_on(self) -> bool | None:
        """Return whether the device reports itself switched on."""
        device = self.device
        if device is None or device.pump_state is None:
            return None
        raw = self.coordinator.sfc_raw.get(device.device_number)
        if raw is not None:
            return raw != _MODE_OFF
        return device.pump_state.device_on

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch the device on."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch the device off."""
        await self._async_set(False)

    async def _async_set(self, on: bool) -> None:
        device = self.device
        if device is None or device.device_number is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            )
        client = self.coordinator.client
        number = device.device_number
        try:
            if _mode_pump(self.coordinator, number):
                # same as the OASE app: PID 0x8038 = 0x00 (off) / previous mode (on)
                if on:
                    value = _restore_mode(self.coordinator, device)
                else:
                    current = self.coordinator.sfc_raw.get(number)
                    if current not in (None, _MODE_OFF):
                        self.coordinator.sfc_last_on[number] = current
                    value = _MODE_OFF
                await client.async_rdm_set(
                    self._gateway_id, rdm.Uid.for_device(number), SFC_PID, bytes([value])
                )
                self.coordinator.sfc_raw[number] = value
                self.coordinator.apply_pump_update(self._device_id, device_on=on)
                await self.coordinator.async_request_refresh()
                return
            try:
                await client.async_set_device_on(self._gateway_id, device.device_number, on)
            except OaseResponseError:
                if on:
                    raise
                _LOGGER.debug("FULL_OFF rejected by device %s, using STANDBY", device.device_number)
                await client.async_rdm_set(
                    self._gateway_id,
                    rdm.Uid.for_device(device.device_number),
                    rdm.Pid.DEVICE_ON,
                    bytes([_POWER_STATE_STANDBY]),
                )
        except OaseGatewayOfflineError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="gateway_offline"
            ) from err
        except OaseError as err:
            _LOGGER.warning("OASE device on/off failed (device %s, on=%s): %r", device.device_number, on, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from err
        self.coordinator.apply_pump_update(self._device_id, device_on=on)
        await self.coordinator.async_request_refresh()


class OaseSfcSwitch(OaseDeviceEntity, SwitchEntity):
    """Local patch (2026-12-01): SFC (Smart Flow Control) of a Titanium pump.

    Writes RDM PID 0x8038 with exactly the bytes the OASE app sends
    (on 0xA5, off 0x19) and reads the live value back on every poll.
    0x00 in that PID means the pump itself is off: then the SFC choice is only
    remembered and applied when the pump is switched on again.
    """

    _attr_name = "SFC"
    _attr_icon = "mdi:waves-arrow-right"

    def __init__(
        self,
        coordinator: OaseDataUpdateCoordinator,
        gateway_id: str,
        device_id: str,
    ) -> None:
        """Initialise the SFC switch."""
        super().__init__(coordinator, gateway_id, device_id)
        self._attr_unique_id = f"{device_id}_sfc"

    @property
    def is_on(self) -> bool | None:
        """Return whether SFC is on (live byte first, cloud status as fallback)."""
        device = self.device
        if device is None:
            return None
        raw = self.coordinator.sfc_raw.get(device.device_number)
        if raw == _MODE_OFF:
            raw = _restore_mode(self.coordinator, device)
        if raw == SFC_ON:
            return True
        if raw == SFC_OFF:
            return False
        if device.pump_state is not None and device.pump_state.fc_status:
            return device.pump_state.fc_status.lower() == "sfcon"
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch SFC on."""
        await self._async_set(SFC_ON)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch SFC off."""
        await self._async_set(SFC_OFF)

    async def _async_set(self, value: int) -> None:
        device = self.device
        if device is None or device.device_number is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            )
        if self.coordinator.sfc_raw.get(device.device_number) == _MODE_OFF:
            # pump is off: writing the mode would switch it on - only remember it
            self.coordinator.sfc_last_on[device.device_number] = value
            self.async_write_ha_state()
            return
        try:
            await self.coordinator.client.async_rdm_set(
                self._gateway_id,
                rdm.Uid.for_device(device.device_number),
                SFC_PID,
                bytes([value]),
            )
        except OaseGatewayOfflineError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="gateway_offline"
            ) from err
        except OaseError as err:
            _LOGGER.warning("OASE SFC set failed (device %s, value=0x%02x): %r", device.device_number, value, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from err
        self.coordinator.sfc_raw[device.device_number] = value
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
