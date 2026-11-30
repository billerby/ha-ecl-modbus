from __future__ import annotations

"""Select platform for ECL Modbus.

Token/enum registers (e.g. 0=Auto, 1=Comfort, 2=Saving...) should be exposed
as SelectEntity so users can choose a mode from a dropdown.

Design:
- Reuse hub + coordinator created in __init__.py (stored in hass.data[DOMAIN][entry_id]).
- Write to Modbus, then update coordinator cache so UI updates immediately.
"""

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, DEFAULT_NAME
from .registers import RegisterDef

_LOGGER = logging.getLogger(__name__)


def _entry_store(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    domain_data = hass.data.setdefault(DOMAIN, {})
    store = domain_data.get(entry.entry_id)
    if not isinstance(store, dict):
        store = {}
        domain_data[entry.entry_id] = store
    return store


class ModbusWriteError(HomeAssistantError):
    """Raised when a Modbus write fails."""


class EclModbusRegisterSelect(CoordinatorEntity, SelectEntity):
    """Select entity for one token/enum register."""

    def __init__(self, coordinator, entry_title: str, hub, reg: RegisterDef) -> None:
        super().__init__(coordinator)
        self._hub = hub
        self._reg = reg

        self._attr_name = f"{entry_title} {reg.name}"
        self._attr_unique_id = f"{DOMAIN}_{reg.key}"

        self._attr_icon = reg.icon

        # Expect reg.value_map: Mapping[int, str]
        self._options_map: dict[int, str] = dict(getattr(reg, "value_map", {}) or {})
        self._reverse_map: dict[str, int] = {label: code for code, label in self._options_map.items()}

        # HA expects list[str]
        self._attr_options = [self._options_map[k] for k in sorted(self._options_map)]

        self._attr_extra_state_attributes = {
            "ecl_modbus_register": reg.address,
            "ecl_modbus_type": reg.reg_type.value,
            "ecl_modbus_writable": True,
        }

    @property
    def device_info(self) -> dict:
        return {
            "identifiers": {(DOMAIN, "ecl_modbus")},
            "name": "ECL Modbus",
            "manufacturer": "Danfoss",
            "model": "ECL 120/220",
        }

    @property
    def current_option(self) -> str | None:
        """Return current option label from coordinator cache."""
        if not self.coordinator.data:
            return None

        raw = self.coordinator.data.get(self._reg.key)
        if raw is None:
            return None

        try:
            code = int(raw)
        except (TypeError, ValueError):
            return None

        return self._options_map.get(code)

    async def async_select_option(self, option: str) -> None:
        """Write selected option to Modbus and update local cache."""
        if option not in self._reverse_map:
            raise ValueError(f"Unknown option: {option}")

        if not getattr(self._reg, "writable", False):
            raise ValueError("Register is not writable")

        code = int(self._reverse_map[option])

        written = await self.hass.async_add_executor_job(self._write_register_value, code)
        if not written:
            return

        # Update coordinator cache immediately (store RAW like reader does)
        if self.coordinator.data is not None:
            self.coordinator.data[self._reg.key] = code

        self.async_write_ha_state()
        # Read back what the ECL actually stored.
        await self.coordinator.async_request_refresh()

    def _write_register_value(self, code: int) -> bool:
        """Blocking write (runs in executor). Returns False if nothing was written.

        Reads the register from the ECL first, under the hub lock, and skips
        the write only when the device already holds the value.
        """
        try:
            with self._hub._lock:  # noqa: SLF001 - same RLock as reads/writes
                current = self._hub.read_value(self._reg)
                if current is not None and int(current) == int(code):
                    _LOGGER.debug(
                        "ECL Modbus: %s already %s, not writing", self._reg.key, code
                    )
                    return False
                self._hub.write_int16(self._reg.address, int(code))
                return True
        except Exception as exc:  # noqa: BLE001
            self._hub.close()  # force reconnect next time
            raise ModbusWriteError(
                f"ECL Modbus: write failed for {self._reg.key} "
                f"(addr={self._reg.address}): {exc}"
            ) from exc


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Select entities for token/enum registers."""
    store = _entry_store(hass, entry)

    coordinator = store.get("coordinator")
    hub = store.get("hub")
    regs: list[RegisterDef] = store.get("registers", [])

    if coordinator is None or hub is None:
        _LOGGER.error("ECL Modbus: select platform missing coordinator/hub (setup order issue)")
        return

    entry_title = entry.data.get(CONF_NAME, DEFAULT_NAME)

    select_regs = [
        r for r in regs
        if getattr(r, "writable", False)
        and getattr(r, "value_map", None)  # must have token map
    ]

    entities: list[SelectEntity] = [
        EclModbusRegisterSelect(coordinator, entry_title, hub, reg) for reg in select_regs
    ]

    async_add_entities(entities, update_before_add=False)