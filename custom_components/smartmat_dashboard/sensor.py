"""Computed inventory-% sensor."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    CONF_LAST_SEEN_ENTITY,
    CONF_SHORT_ID,
    CONF_WEIGHT_ENTITY,
    DOMAIN,
    UID_FULL,
    UID_INVENTORY,
    UID_PRODUCT,
    UID_TARE,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the inventory sensor."""
    async_add_entities([MatInventorySensor(hass, entry)])


def _f(state_obj) -> float | None:
    """Safe float conversion from a State."""
    if state_obj is None:
        return None
    try:
        v = float(state_obj.state)
        if v != v:  # NaN guard
            return None
        return v
    except (TypeError, ValueError):
        return None


class MatInventorySensor(SensorEntity):
    """Percent inventory = clamp((weight - tare) / (full - tare) * 100, 0, 100)."""

    _attr_has_entity_name = True
    _attr_name = "Inventory"
    _attr_icon = "mdi:gauge"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    # No device_class — "battery" was wrong (this is inventory %, not a battery
    # remaining %). HA has no semantic class for "% of full" so leave it off.
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._sid = entry.data[CONF_SHORT_ID]
        self._weight_eid = entry.data[CONF_WEIGHT_ENTITY]
        self._last_seen_eid = entry.data.get(
            CONF_LAST_SEEN_ENTITY,
            self._weight_eid.replace("_weight", "_last_seen"),
        )
        self._tare_eid: str | None = None
        self._full_eid: str | None = None
        self._product_eid: str | None = None
        self._unsub_sources: CALLBACK_TYPE | None = None
        self._attr_unique_id = f"{DOMAIN}_{self._sid}_{UID_INVENTORY}"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, self._sid)})
        self._attr_native_value = None

    @property
    def extra_state_attributes(self) -> dict:
        """Expose related entities so the custom card can auto-wire."""
        return {
            "short_id": self._sid,
            "weight_entity": self._weight_eid,
            "tare_entity": self._tare_eid,
            "full_entity": self._full_eid,
            "product_entity": self._product_eid,
            "last_seen_entity": self._last_seen_eid,
        }

    async def async_added_to_hass(self) -> None:
        """Track input states and companions registered after this sensor."""
        self._sync_companions()
        self.async_on_remove(self._untrack_sources)
        self.async_on_remove(
            self._hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._on_registry_changed
            )
        )
        self._recalc()

    def _sync_companions(self) -> bool:
        """Resolve only this mat's unique IDs and report any binding changes."""
        registry = er.async_get(self._hass)
        prefix = f"{DOMAIN}_{self._sid}_"
        tare = registry.async_get_entity_id("number", DOMAIN, prefix + UID_TARE)
        full = registry.async_get_entity_id("number", DOMAIN, prefix + UID_FULL)
        product = registry.async_get_entity_id("text", DOMAIN, prefix + UID_PRODUCT)

        numbers_changed = (tare, full) != (self._tare_eid, self._full_eid)
        product_changed = product != self._product_eid
        self._tare_eid, self._full_eid, self._product_eid = tare, full, product
        if numbers_changed or self._unsub_sources is None:
            self._untrack_sources()
            sources = [self._weight_eid]
            sources.extend(eid for eid in (tare, full) if eid is not None)
            self._unsub_sources = async_track_state_change_event(
                self._hass, sources, self._on_source_changed
            )
        return numbers_changed or product_changed

    def _untrack_sources(self) -> None:
        if self._unsub_sources is not None:
            self._unsub_sources()
            self._unsub_sources = None

    @callback
    def _on_registry_changed(
        self, event: Event[er.EventEntityRegistryUpdatedData]
    ) -> None:
        if not event.data["entity_id"].startswith(("number.", "text.")):
            return
        if self._sync_companions():
            self._recalc()
            self.async_write_ha_state()

    @callback
    def _on_source_changed(self, _event) -> None:
        # A state event can arrive before the registry event for a reused ID.
        self._sync_companions()
        self._recalc()
        self.async_write_ha_state()

    def _recalc(self) -> None:
        if self._tare_eid is None or self._full_eid is None:
            self._attr_native_value = None
            return
        w = _f(self._hass.states.get(self._weight_eid))
        tare = _f(self._hass.states.get(self._tare_eid))
        full = _f(self._hass.states.get(self._full_eid))
        if w is None or tare is None or full is None or full <= tare:
            self._attr_native_value = None
            return
        pct = (w - tare) / (full - tare) * 100.0
        # 不再封頂 100% — 比設定的 full 多裝就如實顯示 (e.g. 120%).
        # 只擋負值 (秤面比 tare 還輕通常是裝置誤差).
        self._attr_native_value = max(0.0, round(pct, 0))
