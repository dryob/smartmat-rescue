"""Exercise the device and MQTT callbacks in-process, without sockets or threads."""
import datetime as dt
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest


@pytest.fixture
def app(tmp_path, monkeypatch):
    class Clock(dt.datetime):
        elapsed = 0

        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=tz) + dt.timedelta(seconds=cls.elapsed)

    monkeypatch.setattr(dt, "datetime", Clock)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "app"))
    env = {"SMARTMAT_DB": str(tmp_path / "synthetic.db")}
    with (
        patch.dict("os.environ", env, clear=True),
        patch("socket.gethostname", return_value="test"),
        patch.dict(sys.modules),
    ):
        sys.modules.pop("main", None)
        sys.modules.pop("mqtt_bridge", None)
        import main

        main.db_init()
        bridge = main.mqtt_bridge
        bridge.time = SimpleNamespace(monotonic=lambda: Clock.elapsed)
        # Let _mk_client install the real connect/disconnect callbacks on a fake client.
        paho = Mock()
        sys.modules.update({"paho": paho, "paho.mqtt": paho.mqtt, "paho.mqtt.client": paho.mqtt.client})
        bridge._client = bridge._mk_client()
        bridge._client.publish.return_value.rc = 0
        bridge._reannounce_cb = main._reannounce_all

        handler = object.__new__(main.Handler)
        handler._send_json = Mock()
        handler._send_json_raw = Mock()
        yield main, handler, Clock


def run_watchdog_once(bridge):
    bridge._watchdog_stop = Mock()
    bridge._watchdog_stop.wait.side_effect = [False, True]
    bridge._stale_watchdog()


def test_reconnect_rediscovers_devices_without_checking_them_in(app):
    main, handler, clock = app
    bridge = main.mqtt_bridge
    client = bridge._client
    main.upsert_device("cold", None, None)  # Only known from the DB.
    handler._info({"id": "silent"})
    clock.elapsed = bridge.STALE_AFTER_SEC + 1
    run_watchdog_once(bridge)
    handler._settings({"id": "active"})
    seen = {"silent": 0, "active": clock.elapsed}
    clock.elapsed += 10
    client.publish.reset_mock()

    client.on_disconnect(client, None, None, 0)
    client.on_connect(client, None, None, 0)

    expected = {
        f"homeassistant/sensor/smartmat_{did}_{kind}/config": f"smartmat/{did}/availability"
        for did in ("cold", "silent", "active")
        for kind in ("weight", "weight_raw", "battery", "rssi", "last_seen")
    }
    calls = client.publish.call_args_list
    assert calls[0] == call("smartmat/bridge/online", "1", qos=1, retain=True)
    for (topic, payload), kwargs in calls[1:]:
        assert topic in expected
        assert json.loads(payload)["availability_topic"] == expected.pop(topic)
        assert kwargs == {"qos": 1, "retain": True}
    assert not expected
    assert bridge._last_seen_at == seen
    assert bridge._offline_marked == {"silent"}


@pytest.mark.parametrize("query,tare,net", [({"g": ["12.5"]}, 12.5, "87.75"), ({}, 100.25, "0.00")])
def test_tare_of_offline_device_only_republishes_net_weight(app, query, tare, net):
    main, handler, clock = app
    bridge = main.mqtt_bridge
    publish = bridge._client.publish
    handler._measurement({"id": "mat", "md": [{"w": 80}, {"w": 100.25}], "b": 0.9, "r": -60})
    clock.elapsed = 10
    handler._info({"id": "mat"})  # More recent than the last weight.
    clock.elapsed += bridge.STALE_AFTER_SEC + 1
    run_watchdog_once(bridge)
    publish.assert_called_with("smartmat/mat/availability", "offline", qos=0, retain=True)
    publish.reset_mock()

    handler._tare("mat", query)

    handler._send_json.assert_called_once_with({"device_id": "mat", "tare_g": tare})
    assert main.get_tare("mat") == tare
    publish.assert_called_once_with("smartmat/mat/weight", net, qos=0, retain=True)
    assert bridge._last_seen_at == {"mat": 10}
    assert bridge._offline_marked == {"mat"}
    with main.db_connect() as conn:
        assert conn.execute("SELECT last_seen FROM devices").fetchone()[0] == "2026-01-01 00:00:10"
        rows = conn.execute("SELECT weight_g, measured_at, received_at FROM measurements ORDER BY id")
        assert [tuple(row) for row in rows] == [
            (weight, "2026-01-01 00:00:00", "2026-01-01 00:00:00") for weight in (80, 100.25)
        ]


@pytest.mark.parametrize("method", ["_settings", "_info", "_measurement"])
def test_real_check_in_restores_availability_without_weight(app, method):
    main, handler, clock = app
    bridge = main.mqtt_bridge
    publish = bridge._client.publish
    handler._info({"id": "mat"})
    clock.elapsed = bridge.STALE_AFTER_SEC + 1
    run_watchdog_once(bridge)
    publish.reset_mock()

    getattr(handler, method)({"id": "mat"})

    assert publish.call_args_list == [
        call("smartmat/mat/availability", "online", qos=0, retain=True),
        call("smartmat/mat/last_seen", main._to_iso_utc(main.now_utc_str()), qos=0, retain=True),
    ]
    assert bridge._last_seen_at == {"mat": clock.elapsed}
    assert "mat" not in bridge._offline_marked


def test_real_measurement_uses_server_time_and_latest_weight_after_tare(app):
    main, handler, clock = app
    bridge = main.mqtt_bridge
    publish = bridge._client.publish
    main.upsert_device("mat", None, None)
    handler._tare("mat", {"g": ["10"]})
    publish.assert_not_called()
    assert not bridge._last_seen_at
    clock.elapsed = 30

    handler._measurement({
        "id": "mat", "b": 0.875, "r": -55,
        "md": [{"w": 90}, {"w": 123.5, "d": "2018-01-01 01:02:03"}],
    })

    publish.assert_has_calls([
        call("smartmat/mat/availability", "online", qos=0, retain=True),
        call("smartmat/mat/weight", "113.50", qos=0, retain=True),
        call("smartmat/mat/weight_raw", "123.50", qos=0, retain=True),
        call("smartmat/mat/battery", "0.875", qos=0, retain=True),
        call("smartmat/mat/rssi", "-55", qos=0, retain=True),
        call("smartmat/mat/last_seen", "2026-01-01T00:00:30Z", qos=0, retain=True),
    ])
    assert bridge._last_seen_at == {"mat": 30}
