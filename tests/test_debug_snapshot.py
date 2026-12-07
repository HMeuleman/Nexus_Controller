"""Tests for the debug snapshot switch (§10.22) and the planned_power_now sensor."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.core import State

from custom_components.nexus_controller import coordinator as coordinator_module
from custom_components.nexus_controller.const import (
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_ELECTRICITY_PRICE,
    DEBUG_SNAPSHOT_SWITCH,
    SET_DEBUG_SNAPSHOT_HOURS,
    SET_EXPORT_INCLUDES_TAX,
    SET_MIN_DISCHARGE_SOC,
    SET_MIN_EARNINGS,
    SET_PLAN_INTERVAL_S,
)
from custom_components.nexus_controller.coordinator import NexusCoordinator
from custom_components.nexus_controller.switch import NexusDebugSnapshotSwitch


def _plan_coordinator():
    async def executor(function):
        return function()

    start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    forecast = [
        (start, 0.80),
        (start + timedelta(minutes=15), 0.20),
        (start + timedelta(minutes=30), 0.90),
    ]
    return SimpleNamespace(
        battery_capacity_kwh=20.8,
        effective_capacity_kwh=20.8,
        _update_capacity_factor=lambda *args, **kwargs: None,
        price_forecast=list(forecast),
        price_forecast_taxes={s: 0.0 for s, _ in forecast},
        settings={
            SET_MIN_DISCHARGE_SOC: 10,
            SET_MIN_EARNINGS: 0.15,
            SET_EXPORT_INCLUDES_TAX: True,
            SET_PLAN_INTERVAL_S: 900,
        },
        tracker=SimpleNamespace(state=SimpleNamespace(stored_value=0.30)),
        demand_details={"slots": []},
        hass=SimpleNamespace(async_add_executor_job=executor),
        _experimental_solar_quarters=lambda moment, source="ml": {},
        _planner_solar_source=lambda: "ml",
        experimental_quarter_plan={},
        _quarter_commitment=None,
    )


def test_planned_power_now_published_with_the_plan():
    coordinator = _plan_coordinator()
    now = datetime(2026, 11, 9, 12, 5, tzinfo=UTC)
    data = {CONF_BATTERY_SOC: 50.0, "tax_used": 0.0}
    asyncio.run(
        NexusCoordinator._async_experimental_quarter_plan(coordinator, data, now, (10000, 10000))
    )
    assert data["experimental_quarter_plan"] == "experimental"
    planned = data["planned_power_now"]
    assert planned is not None
    # The running quarter is slots[0]; the value must match its planned power.
    slots = coordinator.experimental_quarter_plan["slots"]
    running_start = datetime(2026, 11, 9, 12, 0, tzinfo=UTC).isoformat()
    running = next(s for s in slots if s["forecast_start"] == running_start)
    assert planned == running["power_w"]
    # Without a plan the sensor is unknown.
    coordinator.experimental_quarter_plan = {}
    assert coordinator_module.planned_power_now({}, now) is None


def _snapshot_hass(tmp_path, monkeypatch):
    entities = {
        "sensor.kelder_nexus_controller_sturing_vermogen": State(
            "sensor.kelder_nexus_controller_sturing_vermogen", "1200.0"
        ),
        "sensor.kelder_nexus_controller_sturing_modus": State(
            "sensor.kelder_nexus_controller_sturing_modus", "discharge"
        ),
        "number.kelder_nexus_controller_minimaal_gewenste_winst_per_kwh": State(
            "number.kelder_nexus_controller_minimaal_gewenste_winst_per_kwh", "0.08"
        ),
    }

    async def aej(fn, *args):
        return fn(*args)

    hass = SimpleNamespace(
        states=SimpleNamespace(
            async_entity_ids=lambda: list(entities),
            get=lambda eid: entities.get(eid),
        ),
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts))),
        async_add_executor_job=aej,
    )

    history_rows = {
        "sensor.nexus_controller_elektriciteitsprijs": [
            State(
                "sensor.nexus_controller_elektriciteitsprijs",
                "0.42",
                last_updated=datetime(2026, 12, 4, 6, 0, tzinfo=UTC),
            ),
            State(
                "sensor.nexus_controller_elektriciteitsprijs",
                "0.95",
                last_updated=datetime(2026, 12, 4, 7, 0, tzinfo=UTC),
            ),
        ]
    }

    def fake_get_significant_states(hass_, start, end=None, entity_ids=None, filters=None,
                                    include_start_time_state=True, no_attributes=False):
        return {
            eid: rows
            for eid, rows in history_rows.items()
            if entity_ids is None or eid in entity_ids
        }

    monkeypatch.setattr(
        "homeassistant.components.recorder.history.get_significant_states",
        fake_get_significant_states,
    )
    monkeypatch.setattr(
        coordinator_module,
        "get_instance",
        lambda hass_: SimpleNamespace(async_add_executor_job=aej),
    )
    notifications = []
    monkeypatch.setattr(
        coordinator_module.persistent_notification,
        "async_create",
        lambda hass_, message, title=None, notification_id=None: notifications.append(
            {"message": message, "title": title, "id": notification_id}
        ),
    )
    return hass, entities, notifications


def test_debug_snapshot_writes_bundle_and_notifies(tmp_path, monkeypatch):
    hass, entities, notifications = _snapshot_hass(tmp_path, monkeypatch)
    coordinator = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(
            options={
                CONF_ELECTRICITY_PRICE: "sensor.nexus_controller_elektriciteitsprijs",
                CONF_BATTERY_SOC: "sensor.nexus_controller_batterijlaadniveau_soc",
                CONF_BATTERY_POWER: "sensor.solis_battery_power_net",
            },
            data={},
        ),
        settings={SET_DEBUG_SNAPSHOT_HOURS: 48},
        experimental_quarter_plan={"estimated_profit_eur": 1.23, "slots": []},
        _debug_snapshot_running=False,
    )
    coordinator.configured_entity_id = (
        lambda key: coordinator.entry.options.get(key, coordinator.entry.data.get(key))
    )

    link = asyncio.run(NexusCoordinator.async_debug_snapshot(coordinator))
    assert link is not None and link.startswith("/api/nexus_controller/debug_snapshot?token=")
    assert coordinator._debug_snapshot_running is False
    assert coordinator._debug_snapshot_token in link

    base = tmp_path / "www" / "nexus_controller_debug"
    latest = base / "latest"
    history = json.loads((latest / "history_raw.json").read_text())
    assert history["series"]["sensor.nexus_controller_elektriciteitsprijs"][1][1] == "0.95"
    states = json.loads((latest / "states.json").read_text())
    assert states["settings"][
        "number.kelder_nexus_controller_minimaal_gewenste_winst_per_kwh"
    ] == "0.08"
    assert states["plan_meta"]["estimated_profit_eur"] == 1.23
    assert (latest / "forecast_now.json").exists()
    csv_text = (latest / "quarters.csv").read_text()
    assert csv_text.startswith("quarter_start,price,soc,battery_w_avg,control_mode,control_power")
    assert "0.95" in csv_text
    assert (latest / "README.txt").exists()
    # One fixed-name tgz containing all bundle files.
    import tarfile

    with tarfile.open(base / "nexus_controller_debug.tgz") as tar:
        names = tar.getnames()
    assert sorted(names) == ["README.txt", "forecast_now.json", "history_raw.json",
                            "quarters.csv", "states.json"]
    assert len(notifications) == 1
    assert notifications[0]["id"] == "nexus_controller_debug_snapshot"
    assert link in notifications[0]["message"]
    # The link is the token-gated download view, not the /local path.
    assert "/api/nexus_controller/debug_snapshot?token=" in notifications[0]["message"]
    # §10.27: the message also carries the bare URLs (markdown link + copyable
    # link) and the plain /local/ file as fallback download path.
    msg = notifications[0]["message"]
    assert f"({link})" in msg  # markdown link href
    assert f"Link: {link}" in msg  # bare copyable URL
    assert "/local/nexus_controller_debug/nexus_controller_debug.tgz" in msg


def test_debug_snapshot_serializes_datetime_attributes(tmp_path, monkeypatch):
    """Regression: the Zonneplan forecast attribute contains datetime objects
    (start_date) — the bundle must still be written (json default=ISO)."""
    hass, entities, notifications = _snapshot_hass(tmp_path, monkeypatch)
    forecast_eid = "sensor.zonneplan_current_electricity_tariff"
    entities[forecast_eid] = State(
        forecast_eid,
        "0.42",
        attributes={
            "forecast": [
                {
                    "start_date": datetime(2026, 12, 4, 8, 0, tzinfo=UTC),
                    "datetime": "2026-12-04T07:00:00+00:00",
                    "electricity_price": 42000000,
                }
            ]
        },
    )
    coordinator = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(
            options={
                CONF_ELECTRICITY_PRICE: "sensor.nexus_controller_elektriciteitsprijs",
                "price_forecast_entity": forecast_eid,
            },
            data={},
        ),
        settings={SET_DEBUG_SNAPSHOT_HOURS: 48},
        experimental_quarter_plan={},
        _debug_snapshot_running=False,
    )
    coordinator.configured_entity_id = (
        lambda key: coordinator.entry.options.get(key, coordinator.entry.data.get(key))
    )

    link = asyncio.run(NexusCoordinator.async_debug_snapshot(coordinator))
    assert link is not None and link.startswith("/api/nexus_controller/debug_snapshot?token=")
    forecast_doc = json.loads(
        (tmp_path / "www" / "nexus_controller_debug" / "latest" / "forecast_now.json").read_text()
    )
    assert forecast_doc["forecast"][0]["start_date"] == "2026-12-04T08:00:00+00:00"


def test_debug_snapshot_failure_notifies_instead_of_raising(tmp_path, monkeypatch):
    """A failure while writing must not surface as a service/websocket error."""
    hass, entities, notifications = _snapshot_hass(tmp_path, monkeypatch)

    def bad_path(*parts):
        raise RuntimeError("disk full")

    hass.config = SimpleNamespace(path=bad_path)
    coordinator = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(options={}, data={}),
        settings={SET_DEBUG_SNAPSHOT_HOURS: 48},
        experimental_quarter_plan={},
        _debug_snapshot_running=False,
    )
    coordinator.configured_entity_id = (
        lambda key: coordinator.entry.options.get(key, coordinator.entry.data.get(key))
    )

    result = asyncio.run(NexusCoordinator.async_debug_snapshot(coordinator))
    assert result is None
    assert coordinator._debug_snapshot_running is False
    assert any("mislukt" in n["message"] for n in notifications)


def test_debug_snapshot_switch_triggers_coordinator():
    coordinator = SimpleNamespace(
        entry=SimpleNamespace(entry_id="e1"),
        async_debug_snapshot=AsyncMock(return_value="20260101_000000"),
        _debug_snapshot_running=False,
    )
    switch = NexusDebugSnapshotSwitch(coordinator)
    switch.hass = None
    switch.async_write_ha_state = lambda: None
    assert switch.is_on is False
    assert switch._attr_translation_key == DEBUG_SNAPSHOT_SWITCH
    asyncio.run(switch.async_turn_on())
    coordinator.async_debug_snapshot.assert_awaited_once()
    asyncio.run(switch.async_turn_off())


def test_debug_snapshot_download_view_is_token_gated(tmp_path, monkeypatch):
    """§10.25: GET /api/nexus_controller/debug_snapshot serves the tgz only with the
    per-snapshot token; wrong/missing token -> 404."""
    from aiohttp import web

    from custom_components.nexus_controller.debug_view import NexusDebugSnapshotView

    hass, entities, notifications = _snapshot_hass(tmp_path, monkeypatch)
    coordinator = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(options={}, data={}),
        settings={SET_DEBUG_SNAPSHOT_HOURS: 48},
        experimental_quarter_plan={},
        _debug_snapshot_running=False,
        _debug_snapshot_token=None,
    )
    coordinator.configured_entity_id = (
        lambda key: coordinator.entry.options.get(key, coordinator.entry.data.get(key))
    )
    link = asyncio.run(NexusCoordinator.async_debug_snapshot(coordinator))
    token = link.rsplit("token=", 1)[1]

    view = NexusDebugSnapshotView(hass, coordinator)

    async def call(query: str) -> web.StreamResponse:
        request = SimpleNamespace(query={"token": query} if query else {})
        return await view.get(request)

    assert asyncio.run(call("")).status == 404
    assert asyncio.run(call("wrong")).status == 404
    response = asyncio.run(call(token))
    assert response.status == 200
    assert response.headers["Content-Disposition"].endswith('filename="nexus_controller_debug.tgz"')
    # The served file is the valid tgz written by the snapshot (checked above).
    assert (tmp_path / "www" / "nexus_controller_debug" / "nexus_controller_debug.tgz").is_file()
