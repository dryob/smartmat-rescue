"""Offline checks for inventory bindings with colliding SmartMat suffixes."""

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant.helpers import entity_registry as er

from custom_components.smartmat_dashboard import sensor

MAT_A = "11112222abcd"
MAT_B = "33334444abcd"
DEFAULT = {
    "tare": "number.smartmat_abcd_tare",
    "full": "number.smartmat_abcd_full",
    "product": "text.smartmat_abcd_product",
}
CUSTOM = {
    "tare": "number.flour_empty",
    "full": "number.smartmat_abcd_full_2",
    "product": "text.pantry_flour",
}


class FakeHass:
    """Only the registry, state reads and event subscriptions used by inventory."""

    def __init__(self, monkeypatch):
        self.entries = {}
        self.states = {}
        self.registry_listeners = []
        self.state_listeners = []
        self.bus = SimpleNamespace(async_listen=self.listen)
        registry = SimpleNamespace(
            async_get_entity_id=lambda *key: self.entries.get(key)
        )
        monkeypatch.setattr(er, "async_get", lambda hass: registry)
        monkeypatch.setattr(sensor, "async_track_state_change_event", self.track)

    def listen(self, event_type, action):
        assert event_type == er.EVENT_ENTITY_REGISTRY_UPDATED
        self.registry_listeners.append(action)
        return lambda: self.registry_listeners.remove(action)

    def track(self, hass, entity_ids, action):
        ids = (entity_ids,) if isinstance(entity_ids, str) else tuple(entity_ids)
        assert None not in ids
        listener = (ids, action)
        self.state_listeners.append(listener)
        return lambda: self.state_listeners.remove(listener)

    def set_state(self, entity_id, value):
        self.states[entity_id] = SimpleNamespace(state=str(value))
        for ids, action in list(self.state_listeners):
            if entity_id in ids:
                action(SimpleNamespace(data={"entity_id": entity_id}))

    def register(self, sid, role, entity_id, *, notify=True):
        """Create, rename or remove an entry independently of its state."""
        domain = "text" if role == "product" else "number"
        key = (domain, "smartmat_dashboard", f"smartmat_dashboard_{sid}_{role}")
        if entity_id is None:
            data = {"action": "remove", "entity_id": self.entries.pop(key)}
        else:
            data = {"action": "create", "entity_id": entity_id}
            if key in self.entries:
                old_id = self.entries[key]
                data.update(
                    action="update", old_entity_id=old_id, changes={"entity_id": old_id}
                )
            self.entries[key] = entity_id
        if notify:
            for action in list(self.registry_listeners):
                action(SimpleNamespace(data=data))

    def add_inventory(self, sid, weight_entity):
        entry = SimpleNamespace(data={"short_id": sid, "weight_entity": weight_entity})
        entity = sensor.MatInventorySensor(self, entry)
        entity.async_write_ha_state = Mock()
        asyncio.run(entity.async_added_to_hass())
        return entity


def test_equal_suffix_keeps_registered_ids_separate(monkeypatch):
    hass = FakeHass(monkeypatch)
    for role in DEFAULT:
        hass.register(MAT_A, role, DEFAULT[role])
        hass.register(MAT_B, role, CUSTOM[role])
    original = hass.entries.copy()
    hass.set_state(DEFAULT["tare"], 0)
    hass.set_state(DEFAULT["full"], 1000)
    hass.set_state(CUSTOM["tare"], 100)
    hass.set_state(CUSTOM["full"], 500)
    hass.set_state("sensor.rice_weight", 600)
    hass.set_state("sensor.flour_weight", 200)

    rice = hass.add_inventory(MAT_A, "sensor.rice_weight")
    flour = hass.add_inventory(MAT_B, "sensor.flour_weight")
    assert rice.native_value == 60
    assert flour.native_value == 25
    assert flour.extra_state_attributes == {
        "short_id": MAT_B,
        "weight_entity": "sensor.flour_weight",
        "last_seen_entity": "sensor.flour_last_seen",
        "tare_entity": CUSTOM["tare"],
        "full_entity": CUSTOM["full"],
        "product_entity": CUSTOM["product"],
    }
    assert flour.unique_id == f"smartmat_dashboard_{MAT_B}_inventory"
    assert flour.device_info["identifiers"] == {("smartmat_dashboard", MAT_B)}
    assert hass.entries == original

    hass.set_state(DEFAULT["full"], 800)
    assert rice.native_value == 75
    flour.async_write_ha_state.assert_not_called()
    hass.set_state(CUSTOM["tare"], 0)
    assert flour.native_value == 40
    assert rice.native_value == 75

    # The registry has reassigned the ID, but its events are still queued.
    hass.register(MAT_B, "tare", None, notify=False)
    hass.register(MAT_A, "tare", CUSTOM["tare"], notify=False)
    hass.set_state(CUSTOM["tare"], 100)
    assert flour.native_value is None
    assert flour.extra_state_attributes["tare_entity"] is None


def test_late_companions_never_use_the_other_mat(monkeypatch):
    hass = FakeHass(monkeypatch)
    for role, entity_id in DEFAULT.items():
        hass.register(MAT_A, role, entity_id)
    hass.set_state(DEFAULT["tare"], 0)
    hass.set_state(DEFAULT["full"], 1000)
    hass.set_state("sensor.flour_weight", 300)
    flour = hass.add_inventory(MAT_B, "sensor.flour_weight")
    assert flour.native_value is None
    for role in DEFAULT:
        assert flour.extra_state_attributes[f"{role}_entity"] is None

    hass.set_state(CUSTOM["tare"], 100)
    hass.register(MAT_B, "tare", CUSTOM["tare"])
    assert flour.extra_state_attributes["tare_entity"] == CUSTOM["tare"]
    assert flour.native_value is None
    hass.register(MAT_B, "full", CUSTOM["full"])
    assert flour.native_value is None
    hass.set_state(CUSTOM["full"], 500)
    assert flour.native_value == 50
    hass.set_state("sensor.flour_weight", 600)
    assert flour.native_value == 125

    flour.async_write_ha_state.reset_mock()
    hass.register(MAT_B, "product", CUSTOM["product"])
    assert flour.extra_state_attributes["product_entity"] == CUSTOM["product"]
    flour.async_write_ha_state.assert_called_once_with()


def test_rename_remove_recreate_and_unload(monkeypatch):
    hass = FakeHass(monkeypatch)
    for role, entity_id in DEFAULT.items():
        hass.register(MAT_B, role, entity_id)
    hass.set_state(DEFAULT["tare"], 0)
    hass.set_state(DEFAULT["full"], 1000)
    hass.set_state("sensor.flour_weight", 300)
    flour = hass.add_inventory(MAT_B, "sensor.flour_weight")
    assert flour.native_value == 30

    hass.set_state(CUSTOM["tare"], 100)
    hass.set_state(CUSTOM["full"], 500)
    for role, entity_id in CUSTOM.items():
        hass.register(MAT_B, role, entity_id)
        assert flour.extra_state_attributes[f"{role}_entity"] == entity_id
    assert flour.native_value == 50

    flour.async_write_ha_state.reset_mock()
    for role, entity_id in DEFAULT.items():
        hass.register(MAT_A, role, entity_id)
    hass.set_state(DEFAULT["tare"], 200)
    hass.set_state(DEFAULT["full"], 600)
    flour.async_write_ha_state.assert_not_called()
    hass.set_state(CUSTOM["full"], 900)
    assert flour.native_value == 25

    hass.register(MAT_B, "product", None)
    assert flour.extra_state_attributes["product_entity"] is None
    assert flour.native_value == 25
    hass.register(MAT_B, "full", None)
    assert flour.extra_state_attributes["full_entity"] is None
    assert flour.native_value is None
    flour.async_write_ha_state.reset_mock()
    hass.set_state(CUSTOM["full"], 400)
    flour.async_write_ha_state.assert_not_called()
    hass.set_state("number.flour_refill", 600)
    hass.register(MAT_B, "full", "number.flour_refill")
    assert flour.native_value == 40

    flour._call_on_remove_callbacks()
    assert not hass.state_listeners
    assert not hass.registry_listeners
