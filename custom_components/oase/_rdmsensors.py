"""Local patch (Claude, 2026-12-01): expose the built-in RDM sensors of OASE pumps.

On setup each connected pump (not filters, not LED controllers) is asked for
DEVICE_INFO (sensor count) and SENSOR_DEFINITION (0x0200) per sensor; one HA
sensor is created per definition, named after the device's own description.
Values are read live with SENSOR_VALUE (0x0201) on every coordinator poll.
Read-only: only RDM GET commands are sent.
"""

from __future__ import annotations

import logging
import struct
from dataclasses import dataclass

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory
from pyoase import OaseError, rdm

from . import _filter
from .entity import OaseDeviceEntity

_LOGGER = logging.getLogger(__name__)

PID_DEVICE_INFO = 0x0060
PID_SENSOR_DEFINITION = 0x0200
PID_SENSOR_VALUE = 0x0201

# RDM (E1.20) unit codes -> (HA unit, device class)
_UNITS = {
    0x01: ("°C", SensorDeviceClass.TEMPERATURE),
    0x02: ("V", SensorDeviceClass.VOLTAGE),
    0x04: ("V", SensorDeviceClass.VOLTAGE),
    0x05: ("A", SensorDeviceClass.CURRENT),
    0x07: ("A", SensorDeviceClass.CURRENT),
    0x08: ("Hz", SensorDeviceClass.FREQUENCY),
    0x0A: ("W", SensorDeviceClass.POWER),
}
# RDM prefix codes -> factor
_PREFIX = {0x00: 1, 0x01: 0.1, 0x02: 0.01, 0x03: 0.001, 0x11: 10, 0x12: 100, 0x13: 1000}
# Device descriptions (lower case, "_" removed) -> (German name, primary?, unit override)
_NAMES = {
    "electronicboardtemperature": ("Elektronik-Temperatur", True, None),
    "electronicboardtemp": ("Interne Temperatur", True, None),
    "boardtemperature": ("Elektronik-Temperatur", True, None),
    "watertemperature": ("Wassertemperatur", True, None),
    "watertemp": ("Wassertemperatur in der Pumpe", True, None),
    "motorcurrent": ("Motorstrom", False, None),
    "currentconsumption": ("Motorstrom", False, None),
    "power": ("Leistungsaufnahme", True, None),
    "inputpower": ("Leistungsaufnahme", True, None),
    "powervoltage": ("Netzspannung", False, None),
    "actualspeed": ("Drehzahl", True, "U/min"),
    "pwm": ("PWM", False, None),
    "motorfailurecount": ("Motorfehler", False, None),
    "reedkontact": ("Reedkontakt", False, None),
    "sfcfunction": ("SFC-Rohwert", False, None),
}
_HIDDEN = {"dummy"}


@dataclass(frozen=True)
class SensorDef:
    number: int
    sensor_no: int
    description: str
    unit_code: int
    prefix_code: int


def _is_pump(device) -> bool:
    return (
        device.device_number is not None
        and device.is_connected
        and not device.is_led
        and not _filter.is_filter(device)
    )


async def async_discover(client, gateway_id: str, number: int) -> list[SensorDef]:
    uid = rdm.Uid.for_device(number)
    try:
        info = await client.async_rdm_get(gateway_id, uid, PID_DEVICE_INFO)
    except OaseError as err:
        _LOGGER.debug("pump %s: DEVICE_INFO failed: %s", number, err)
        return []
    # DEVICE_INFO is 19 bytes; the sensor count is the last one (offset 18).
    count = info[18] if len(info) >= 19 else 0
    defs: list[SensorDef] = []
    for n in range(count):
        try:
            resp = await client.async_rdm_request(
                gateway_id, uid, rdm.CommandClass.GET_COMMAND, PID_SENSOR_DEFINITION, bytes([n])
            )
        except OaseError as err:
            _LOGGER.debug("pump %s: sensor %s definition failed: %s", number, n, err)
            continue
        d = resp.data
        if len(d) < 13:
            continue
        desc = d[13:].split(b"\0", 1)[0].decode("ascii", "replace").strip()
        defs.append(SensorDef(number, d[0], desc or f"Sensor {d[0]}", d[2], d[3]))
        _LOGGER.info("pump %s: sensor %s = %r unit=%#x prefix=%#x", number, d[0], desc, d[2], d[3])
    return defs


async def async_read_values(coordinator) -> None:
    """Called from the coordinator on every poll."""
    for (gateway_id, number), defs in coordinator.rdm_sensor_defs.items():
        uid = rdm.Uid.for_device(number)
        for sdef in defs:
            try:
                resp = await coordinator.client.async_rdm_request(
                    gateway_id, uid, rdm.CommandClass.GET_COMMAND, PID_SENSOR_VALUE,
                    bytes([sdef.sensor_no]),
                )
            except OaseError as err:
                _LOGGER.debug("pump %s: sensor %s read failed: %s", number, sdef.sensor_no, err)
                continue
            if len(resp.data) >= 3:
                coordinator.rdm_sensor_values[(number, sdef.sensor_no)] = struct.unpack(
                    ">h", resp.data[1:3]
                )[0]


async def async_entities(coordinator) -> list:
    entities: list = []
    for gateway in coordinator.data.gateways:
        if not gateway.is_online or not coordinator.gateway_enabled(gateway.id):
            continue
        for device in gateway.devices:
            if device.id is None or not _is_pump(device):
                continue
            defs = await async_discover(coordinator.client, gateway.id, device.device_number)
            if not defs:
                continue
            coordinator.rdm_sensor_defs[(gateway.id, device.device_number)] = defs
            entities.extend(RdmSensor(coordinator, gateway.id, device.id, sdef) for sdef in defs)
    if entities:
        await async_read_values(coordinator)
    return entities


class RdmSensor(OaseDeviceEntity, SensorEntity):
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, gateway_id: str, device_id: str, sdef: SensorDef) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._sdef = sdef
        key = sdef.description.lower().replace("_", "")
        name, primary, unit_override = _NAMES.get(
            key, (sdef.description.replace("_", " "), False, None)
        )
        self._attr_name = name
        self._attr_unique_id = f"{device_id}_rdm_sensor_{sdef.sensor_no}"
        unit = _UNITS.get(sdef.unit_code)
        if unit:
            self._attr_native_unit_of_measurement, self._attr_device_class = unit
        if unit_override:
            self._attr_native_unit_of_measurement = unit_override
        self._factor = _PREFIX.get(sdef.prefix_code, 1)
        if not primary:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
        if key in _HIDDEN:
            self._attr_entity_registry_enabled_default = False

    @property
    def available(self) -> bool:
        return super().available and (
            (self._sdef.number, self._sdef.sensor_no) in self.coordinator.rdm_sensor_values
        )

    @property
    def native_value(self):
        raw = self.coordinator.rdm_sensor_values.get((self._sdef.number, self._sdef.sensor_no))
        if raw is None:
            return None
        value = raw * self._factor
        return round(value, 3) if self._factor != 1 else raw
