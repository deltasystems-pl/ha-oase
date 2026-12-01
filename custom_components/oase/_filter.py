"""Local patch (Claude, 2026-12-01): OASE ProfiClear Premium drum filter (EGC).

Mapped on a "Premium L gr" (Drumfilter Controller V1120211013) by reading all
its RDM parameters while the owner changed settings in the OASE app:

    0x8029  rinse duration, seconds (app: "Spüldauer", default 10)
    0x802B  forced rinse interval, minutes (app: "Zwangsspülung", max 60)
    0x802E  total number of rinses (u32, increments per rinse)
    0x0201  sensors 0..7 (names reported by the device itself, see SENSORS)

Unknown and therefore never written: 0x802A, 0x802C, 0x802D, 0x8030,
0x8034-0x8038, 0x803A. All values are read live on every poll.
"""

from __future__ import annotations

import logging
import struct
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfElectricCurrent, UnitOfTemperature, UnitOfTime
from homeassistant.exceptions import HomeAssistantError
from pyoase import OaseError, rdm

from .entity import OaseDeviceEntity

_LOGGER = logging.getLogger(__name__)

DEVICE_TYPE = "GardenFilter"
PID_RINSE_DURATION = 0x8029
PID_FORCED_INTERVAL = 0x802B
PID_TOTAL_RINSES = 0x802E
PID_SENSOR_VALUE = 0x0201

# sensor number -> (key, name, kind, extra)
SENSORS: dict[int, tuple[str, str, str, dict[str, Any]]] = {
    0: ("board_temperature", "Elektronik-Temperatur", "sensor",
        {"unit": UnitOfTemperature.CELSIUS, "device_class": SensorDeviceClass.TEMPERATURE,
         "diagnostic": True, "scale": 1}),
    1: ("water_temperature", "Wassertemperatur", "sensor",
        {"unit": UnitOfTemperature.CELSIUS, "device_class": SensorDeviceClass.TEMPERATURE,
         "diagnostic": False, "scale": 1}),
    2: ("motor_current", "Motorstrom", "sensor",
        {"unit": UnitOfElectricCurrent.AMPERE, "device_class": SensorDeviceClass.CURRENT,
         "diagnostic": True, "scale": 0.1}),
    3: ("floater_1", "Schwimmer 1", "binary", {"device_class": None}),
    4: ("floater_2", "Schwimmer 2", "binary", {"device_class": None}),
    5: ("cover", "Deckel", "binary", {"device_class": BinarySensorDeviceClass.OPENING}),
    6: ("rinses_24h", "Spülungen 24 h", "sensor",
        {"unit": "Spülungen", "device_class": None, "diagnostic": False, "scale": 1}),
    7: ("rinses_48h", "Spülungen 48 h", "sensor",
        {"unit": "Spülungen", "device_class": None, "diagnostic": False, "scale": 1}),
}


def is_filter(device) -> bool:
    return device.device_type == DEVICE_TYPE and device.device_number is not None


async def async_read(client, gateway_id: str, number: int) -> dict[str, Any]:
    """Read all known filter values live (RDM GET only)."""
    uid = rdm.Uid.for_device(number)
    out: dict[str, Any] = {}
    for key, pid in (("rinse_duration", PID_RINSE_DURATION), ("forced_interval", PID_FORCED_INTERVAL)):
        try:
            data = await client.async_rdm_get(gateway_id, uid, pid)
            out[key] = data[0] if data else None
        except OaseError as err:
            _LOGGER.debug("filter %s read %s failed: %s", number, key, err)
    try:
        data = await client.async_rdm_get(gateway_id, uid, PID_TOTAL_RINSES)
        out["total_rinses"] = int.from_bytes(data[:4], "big") if len(data) >= 4 else None
    except OaseError as err:
        _LOGGER.debug("filter %s read total failed: %s", number, err)
    for sensor_no, (key, *_rest) in SENSORS.items():
        try:
            resp = await client.async_rdm_request(
                gateway_id, uid, rdm.CommandClass.GET_COMMAND, PID_SENSOR_VALUE, bytes([sensor_no])
            )
            data = resp.data
            if len(data) >= 3:
                out[key] = struct.unpack(">h", data[1:3])[0]
        except OaseError as err:
            _LOGGER.debug("filter %s read sensor %s failed: %s", number, sensor_no, err)
    return out


def entities_for(coordinator, platform: str) -> list:
    entities: list = []
    for gateway in coordinator.data.gateways:
        for device in gateway.devices:
            if device.id is None or not is_filter(device):
                continue
            if platform == "sensor":
                entities.append(FilterTotalRinsesSensor(coordinator, gateway.id, device.id))
                entities.extend(
                    FilterSensor(coordinator, gateway.id, device.id, key, name, extra)
                    for key, name, kind, extra in SENSORS.values() if kind == "sensor"
                )
            elif platform == "binary_sensor":
                entities.extend(
                    FilterBinarySensor(coordinator, gateway.id, device.id, key, name, extra)
                    for key, name, kind, extra in SENSORS.values() if kind == "binary"
                )
            elif platform == "number":
                entities.append(FilterNumber(
                    coordinator, gateway.id, device.id, "rinse_duration", "Spüldauer",
                    PID_RINSE_DURATION, UnitOfTime.SECONDS, 1, 60, "mdi:timer-sand"))
                entities.append(FilterNumber(
                    coordinator, gateway.id, device.id, "forced_interval", "Zwangsspülung alle",
                    PID_FORCED_INTERVAL, UnitOfTime.MINUTES, 1, 60, "mdi:timer-refresh-outline"))
    return entities


class _FilterEntity(OaseDeviceEntity):
    def __init__(self, coordinator, gateway_id: str, device_id: str, key: str, name: str) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._key = key
        self._attr_name = name
        self._attr_unique_id = f"{device_id}_filter_{key}"

    @property
    def _values(self) -> dict[str, Any]:
        device = self.device
        if device is None:
            return {}
        return self.coordinator.filter_data.get(device.device_number, {})

    @property
    def available(self) -> bool:
        return super().available and self._key in self._values


class FilterSensor(_FilterEntity, SensorEntity):
    def __init__(self, coordinator, gateway_id, device_id, key, name, extra) -> None:
        super().__init__(coordinator, gateway_id, device_id, key, name)
        self._scale = extra["scale"]
        self._attr_native_unit_of_measurement = extra["unit"]
        self._attr_device_class = extra["device_class"]
        self._attr_state_class = SensorStateClass.MEASUREMENT
        if extra["diagnostic"]:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if key.startswith("rinses"):
            self._attr_icon = "mdi:rotate-right"

    @property
    def native_value(self):
        raw = self._values.get(self._key)
        if raw is None:
            return None
        return round(raw * self._scale, 1) if self._scale != 1 else raw


class FilterTotalRinsesSensor(_FilterEntity, SensorEntity):
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "Spülungen"
    _attr_icon = "mdi:counter"

    def __init__(self, coordinator, gateway_id, device_id) -> None:
        super().__init__(coordinator, gateway_id, device_id, "total_rinses", "Spülungen gesamt")

    @property
    def native_value(self):
        return self._values.get(self._key)


class FilterBinarySensor(_FilterEntity, BinarySensorEntity):
    def __init__(self, coordinator, gateway_id, device_id, key, name, extra) -> None:
        super().__init__(coordinator, gateway_id, device_id, key, name)
        self._attr_device_class = extra["device_class"]
        if key.startswith("floater"):
            self._attr_icon = "mdi:waves-arrow-up"

    @property
    def is_on(self) -> bool | None:
        raw = self._values.get(self._key)
        return None if raw is None else raw != 0


class FilterNumber(_FilterEntity, NumberEntity):
    _attr_mode = NumberMode.BOX
    _attr_native_step = 1

    def __init__(self, coordinator, gateway_id, device_id, key, name, pid, unit, vmin, vmax, icon) -> None:
        super().__init__(coordinator, gateway_id, device_id, key, name)
        self._pid = pid
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = vmin
        self._attr_native_max_value = vmax
        self._attr_icon = icon

    @property
    def native_value(self):
        return self._values.get(self._key)

    async def async_set_native_value(self, value: float) -> None:
        device = self.device
        if device is None:
            raise HomeAssistantError("Filter nicht gefunden")
        try:
            await self.coordinator.client.async_rdm_set(
                self._gateway_id, rdm.Uid.for_device(device.device_number), self._pid,
                bytes([int(value)]),
            )
        except OaseError as err:
            _LOGGER.warning("filter set %s=%s failed: %r", self._key, value, err)
            raise HomeAssistantError(f"Filter hat den Wert {int(value)} abgelehnt") from err
        self.coordinator.filter_data.setdefault(device.device_number, {})[self._key] = int(value)
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
