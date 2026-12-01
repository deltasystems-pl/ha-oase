"""Local patch (Claude, 2026-12-01): classify ProfiClear drum filter rinses.

The filter only reports a total rinse counter (0x802E). Each increment is
classified on the HA side:

* "manuell"       - the HA rinse button was pressed shortly before
* "zwang"         - the rinse came one forced-rinse interval (0x802B, minutes)
                    after the previous rinse or the previous forced rinse
* "verschmutzung" - any earlier rinse (float switch / dirt). If a float sensor
                    was seen "on" around the rinse, ``schwimmer_bestaetigt`` is set.
* "unbekannt"     - no reference time yet (first rinse after the history is empty)

A manual rinse started from the OASE app cannot be told apart from a dirt
rinse. State (last rinse times, per-type totals) is kept in an HA Store, an
event ``oase_filter_rinse`` is fired for every rinse.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.helpers.storage import Store

from . import _filter
from .entity import OaseDeviceEntity

_LOGGER = logging.getLogger(__name__)

TOLERANCE = 120  # seconds, covers 30 s polling + rinse duration
MANUAL_WINDOW = 120  # seconds after a button press
TYPES = {
    "verschmutzung": "Verschmutzung (Schwimmer)",
    "zwang": "Zwangsspülung",
    "manuell": "Manuell (Home Assistant)",
    "unbekannt": "Unbekannt",
}
EVENT = "oase_filter_rinse"


class RinseTracker:
    def __init__(self, hass) -> None:
        self.hass = hass
        self.store = Store(hass, 1, "oase_filter_rinses")
        self.data: dict = {}
        self.loaded = False
        self.manual_pressed: dict[int, float] = {}
        self.float_seen: dict[int, float] = {}

    async def async_load(self) -> None:
        if not self.loaded:
            self.data = await self.store.async_load() or {}
            self.loaded = True

    def dev(self, number: int) -> dict:
        return self.data.setdefault(
            str(number),
            {"counter": None, "last": None, "last_forced": None, "last_type": None,
             "last_gap_min": None, "last_float": False,
             "totals": {k: 0 for k in TYPES}},
        )


def _button_pressed_at(coordinator, number: int) -> float:
    """Last press time of the HA rinse button (its state survives restarts)."""
    from homeassistant.helpers import entity_registry as er

    for gateway in coordinator.data.gateways if coordinator.data else []:
        for device in gateway.devices:
            if device.device_number != number or device.id is None:
                continue
            eid = er.async_get(coordinator.hass).async_get_entity_id(
                "button", "oase", f"{device.id}_filter_manual_rinse"
            )
            state = coordinator.hass.states.get(eid) if eid else None
            try:
                return datetime.fromisoformat(state.state).timestamp() if state else 0.0
            except ValueError:
                return 0.0
    return 0.0


def _ts(value) -> float | None:
    return datetime.fromisoformat(value).timestamp() if value else None


async def async_process(coordinator) -> None:
    tracker: RinseTracker = coordinator.rinse_tracker
    await tracker.async_load()
    changed = False
    now = time.time()
    for number, values in coordinator.filter_data.items():
        counter = values.get("total_rinses")
        if counter is None:
            continue
        if values.get("floater_1") or values.get("floater_2"):
            tracker.float_seen[number] = now
        d = tracker.dev(number)
        if d["counter"] is None or counter < d["counter"]:
            d["counter"] = counter
            changed = True
            continue
        new = counter - d["counter"]
        if new <= 0:
            continue
        interval = (values.get("forced_interval") or 60) * 60
        for _ in range(min(new, 5)):
            last, last_forced = _ts(d["last"]), _ts(d["last_forced"])
            float_ok = now - tracker.float_seen.get(number, 0) < 90
            if now - max(tracker.manual_pressed.get(number, 0), _button_pressed_at(coordinator, number)) < MANUAL_WINDOW:
                kind = "manuell"
            elif last is None and last_forced is None:
                kind = "verschmutzung" if float_ok else "unbekannt"
            elif any(ref and abs((now - ref) - interval) <= TOLERANCE for ref in (last, last_forced)):
                kind = "zwang"
            else:
                kind = "verschmutzung"
            gap = round((now - last) / 60, 1) if last else None
            stamp = datetime.fromtimestamp(now, timezone.utc).isoformat()
            d["totals"][kind] = d["totals"].get(kind, 0) + 1
            d.update(last=stamp, last_type=kind, last_gap_min=gap, last_float=float_ok)
            if kind == "zwang":
                d["last_forced"] = stamp
            coordinator.hass.bus.async_fire(
                EVENT,
                {"device_number": number, "art": kind, "art_text": TYPES[kind],
                 "abstand_min": gap, "schwimmer_bestaetigt": float_ok, "zaehler": counter},
            )
            _LOGGER.debug("filter %s rinse: %s gap=%s float=%s", number, kind, gap, float_ok)
        d["counter"] = counter
        changed = True
    if changed:
        await tracker.store.async_save(tracker.data)


def entities_for(coordinator) -> list:
    out: list = []
    for gateway in coordinator.data.gateways:
        if not coordinator.gateway_enabled(gateway.id):
            continue
        for device in gateway.devices:
            if device.id is None or not _filter.is_filter(device):
                continue
            out.append(LastRinseSensor(coordinator, gateway.id, device.id))
            out.extend(RinseTypeCounter(coordinator, gateway.id, device.id, k) for k in TYPES if k != "unbekannt")
    return out


class _RinseEntity(OaseDeviceEntity):
    @property
    def _d(self) -> dict | None:
        device = self.device
        if device is None:
            return None
        return self.coordinator.rinse_tracker.data.get(str(device.device_number))


class LastRinseSensor(_RinseEntity, SensorEntity):
    _attr_name = "Letzte Spülung"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:rotate-right"

    def __init__(self, coordinator, gateway_id, device_id) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._attr_unique_id = f"{device_id}_last_rinse"

    @property
    def native_value(self):
        d = self._d
        return datetime.fromisoformat(d["last"]) if d and d.get("last") else None

    @property
    def extra_state_attributes(self):
        d = self._d or {}
        kind = d.get("last_type")
        return {
            "art": TYPES.get(kind) if kind else None,
            "art_kurz": kind,
            "abstand_min": d.get("last_gap_min"),
            "schwimmer_bestaetigt": d.get("last_float"),
        }


class RinseTypeCounter(_RinseEntity, SensorEntity):
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = "Spülungen"
    _attr_icon = "mdi:counter"

    def __init__(self, coordinator, gateway_id, device_id, kind: str) -> None:
        super().__init__(coordinator, gateway_id, device_id)
        self._kind = kind
        self._attr_name = {"verschmutzung": "Spülungen Verschmutzung",
                           "zwang": "Zwangsspülungen",
                           "manuell": "Spülungen manuell"}[kind]
        self._attr_unique_id = f"{device_id}_rinses_{kind}"

    @property
    def native_value(self):
        d = self._d
        return (d or {}).get("totals", {}).get(self._kind, 0) if d is not None else 0
