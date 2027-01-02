# Nexus Controller — how the planner works (current implementation)

> Status: descriptive document of the code as it exists on `main` (v0.6.2).
> New features will be described in a later section of this document.

## 1. Big picture: two layers

```
price forecast (entity attr) ─┐
                               ├─► quarter planner (every plan_interval_s, default 900 s) ─► experimental_quarter_plan (sensor attrs)
ML solar hourly (optional) ────┘            │ per-15-min slot: power_w, charge_source, discharge_mode, soc_pct
                                             ▼
                          per control sample (~10 s): _planner_action() validates the current slot
                                             │ against live measurements
                                             ▼
                          _async_control(): watchdog → current_plan_dispatch() → PID (NOM modes) or direct power
                                             ▼
                          actuator → Solis charge/discharge switches + power numbers
```

1. **Quarter planner** (`quarter_planner.py`, pure/offline functions): decides *per 15-minute
   quarter* a battery power for the whole price-forecast horizon. Scheduled by the coordinator
   every `plan_interval_s` (default 900 s, wall-clock aligned, ticking 2 min before each
   interval ends — earlier when settings changed), published as the
   `experimental_quarter_plan` dict on sensor `sensor.kelder_nexus_controller_experimenteel_kwartierplan`.
2. **Per-sample controller** (coordinator + `control.py`): every grid sample (~10 s, `sample_estimator`)
   validates the planner's *current* slot against live measurements and turns it into a device
   command — either a fixed power or a closed-loop PID for the NOM modes.

A fallback "shadow" strategy (`shadow.py`) computes a proposal when the planner override is off;
it is also what is published as `shadow_mode`/`shadow_power`/`shadow_reason` sensors.

## 2. The five actions and where they come from

`DispatchPlan(mode, power_w, reason)` (`dispatch.py:24`) — `mode` is one of
`"idle" | "charge" | "discharge"`, `power_w` is a non-negative magnitude.

| Action | `mode` / fields | Typical `reason` | How executed |
|---|---|---|---|
| idle | `idle`, 0 W | `no_dispatch_condition`, `planned_idle_or_limit`, `planner_unavailable_or_stale`, … | nothing written (release) |
| discharge power x | `discharge`, fixed x W | `planned_export`, `export_discharge` | open-loop: actuator set to x |
| charge power x | `charge`, fixed x W | `planned_grid_charge`, `low_price_charge`, `net_charge` | open-loop: actuator set to x |
| NOM discharge (cover house load) | `discharge`, capped at `demand = grid_import_w + battery_power_w` | `high_price_no_solar_reduce_import` | **PID closed loop** (`PID_REASONS`, `coordinator.py:137`) to zero the meter, shifted by `SET_DISCHARGE_OFFSET` |
| NOM charge (absorb PV surplus) | `charge`, capped at `surplus = -(grid_import_w + battery_power_w)` and `pv_power_w` | `pv_surplus_reduce_export` | **PID closed loop** on export → 0 |

The plan slot carries the intent: `power_w` (sign: **+ = discharge, − = charge** in
`plan_quarters` output), `charge_source` (`"grid"` | `"solar"` | `"none"`), `discharge_mode`
(`"nom"` | `"export"` | `"none"`), annotated in `coordinator.py:1366-1381`:
`discharge_mode = "nom" if 0 < power_w <= house_demand else "export" if power_w > 0 else "none"`.

## 3. Quarter plan generation

- Scheduled in `_schedule_experimental_quarter_plan` (`coordinator.py:1134`): at most one task at a
  time, on wall-clock aligned ticks every `plan_interval_s` (default 900 s), or sooner when
  `_quarter_refresh_pending` was set by `set_setting()` for
  planner-relevant keys (`min_discharge_soc`, `min_earnings_per_kwh`, `export_includes_tax`,
  `tax`, `reserved_room_w`).
- `_async_experimental_quarter_plan` (`coordinator.py:1204`) builds inputs:
  - **Prices**: `forecast_quarters_with_current(self.price_forecast, now)`
    (`quarter_planner.py:156`) — current partial quarter first with its *remaining* duration
    (`duration_hours < 0.25`), then up to 199 full 15-min quarters; gaps or >200 points → no plan.
  - **Taxes per quarter**: `price_forecast_taxes` (0 if `SET_EXPORT_INCLUDES_TAX`).
  - **Solar per slot**: `_experimental_solar_quarters(now)` (`coordinator.py:1372`) reads the
    configured ML entities (`hourly_forecast` attr for today, `hours` for tomorrow), split into UTC
    quarter kWh by `hourly_forecast_quarters()` (`solar.py:15`). Slot kWh =
    `quarter_kwh * duration / 0.25`. If not all plan slots are covered, `solar_input = None`
    (solar omitted from planning, `solar_included: false`).
  - **House load**: per-slot predicted demand `house_forecast_w` from `demand_details["slots"][i]["total_w"]` (`None` = unknown → NOM gates off for that slot).
  - **Economics**: `min_profit = SET_MIN_EARNINGS`; `initial_value = tracker.state.stored_value`
    (value of energy already in the battery); `export_reserve = _export_reserve_soc(min_soc, …)`
    = 30 % unless export includes tax.
- `plan_quarters(...)` (`quarter_planner.py:184`) — dynamic program:
  - Slots are the price quarters; each slot's power is 0 (idle), −charge_w (grid charge) or
    −surplus fraction (solar charge), or +discharge_w.
  - A **cycle** = one contiguous charge block followed by one contiguous discharge block that
    returns to the same inventory level. Grid cycles must earn ≥ `min_profit` per kWh sold
    (sale price net of export tax minus purchase price). Solar cycles charge from PV surplus
    valued at the forgone export price (price − tax) and must also clear the margin.
  - Existing inventory (`stored_value`) may be sold down across a bounded set of levels
    ("initial" moves); a deficit below `min_soc` is replenished first.
  - `sale_limit` caps discharge power so that, below the export reserve, the battery does not
    discharge more than house load minus solar (i.e. planning already embeds NOM behaviour).
  - Efficiency: fixed 97 % per direction (`ONE_WAY_EFFICIENCY`); `use_power_efficiency=False` in
    production. Work is bounded by `MAX_PLANNER_WORK` (20 M) → `ValueError` → plan aborted.
- Output per slot (`coordinator.py:1323-1365`): `start`, `forecast_start`, `duration_hours`,
  `price_eur_kwh`, `export_tax_eur_kwh`, `power_w`, `charge_source`, `soc_pct`, plus
  `solar_forecast_kwh` and `discharge_mode` (except the active slot, which is prepended from the
  previous plan's matching slot = `_quarter_commitment`, so an in-progress quarter keeps its
  committed power). If the committed slot's price/tax quote no longer matches the current
  forecast (e.g. the export-tax switch changed), the stale commitment is dropped and a fresh
  plan is generated instead of staying unavailable (§10.9).
- Published as `self.experimental_quarter_plan` with metadata (`generated_at`,
  `minimum_earnings_eur_kwh`, `estimated_profit_eur`, `solar_included`,
  `limitations`, …) and sensor state `"experimental"` (else `"unavailable"`).

## 4. Validation and execution within the quarter

Every control sample (`_refresh` pipeline, `coordinator.py:537-548`):

1. `_plan(...)` (`coordinator.py:1517`) computes the *shadow* proposal (fallback strategy, see §6).
2. `_async_powersave_step(...)` runs first; it calls `_planner_action` (`coordinator.py:1879`) to
   know whether the plan wants work now and uses `schedule_window(plan slots, now)` for the next
   planned work — the quarter plan also drives inverter powersave (on/off, cooldown, maintenance).
3. `_async_control(data, plan, phases, battery_power, limits)` (`coordinator.py:1613`):
   - control off and no manual mode → idle.
   - `planner_active = SET_PLANNER_OVERRIDE and not manual` (default **on**; `SET_CONTROL_ENABLED`
     gates whether anything is written at all).
   - **Watchdog**: on each new grid sample, if the planner is active and control was on,
     `_planner_action` is recomputed; if it returns non-idle, the *previous* mode/power is kept
     (no flapping within the quarter).
   - If planner active: `plan = watchdog_plan or _planner_action(...)`.
   - `_planner_action` (`coordinator.py:2138`) validates the stored plan against live state:
     plan age ≤ 360 s, `minimum_earnings` unchanged (else the `_quarter_commitment` slot must match
     on `forecast_start/power_w/charge_source/discharge_mode`), slot quotes must still match the
     price forecast, **current price must equal the slot's quoted price** (else
     `planner_price_mismatch` → idle), the current time must fall inside a slot, then
     `current_plan_dispatch(...)` (`quarter_planner.py:63`, called at `coordinator.py:2228`):
     - freshness gate: `measurement_ages_fresh` — phase-group heartbeat plus SOC and battery-power
       reports within `max(120 s, 3 × sample interval)`;
     - `power_w > 0`, `discharge_mode == "nom"`, SOC > min → discharge capped at
       `min(plan power, max_discharge, demand, 10 kW)` (NOM);
     - `power_w > 0`, `discharge_mode == "export"`, SOC > export reserve (or SOC > min SOC
       when the slot carries `export_below_reserve_ok`, §10.16) → discharge
       `min(plan power, max_discharge, 10 kW)`;
     - `power_w < 0`, `charge_source == "solar"` → charge capped at measured surplus and PV;
     - `power_w < 0`, `charge_source == "grid"` → charge `min(-power, max_charge, 10 kW)`;
     - anything else → idle.
   - Execution: if `plan.reason in PID_REASONS` (`"high_price_no_solar_reduce_import"`,
     `"pv_surplus_reduce_export"`) → `_pid_command` (`coordinator.py:1722`) runs
     `simulate_closed_loop_step` (`control.py:117`) on the measured net import, with setpoint
     shifted by `SET_DISCHARGE_OFFSET` (discharge settles at that much export), output capped at
     `min(limits, plan.power_w)`, and a `SET_MIN_CONTROL_POWER` floor below which → idle.
     Deadband handling holds ≥ `HOLD_POWER_W = 50 W` (`deadband_hold`, `overshoot_ease`).
   - All other modes → open-loop: the actuator gets `plan.mode` + `plan.power_w` directly.
   - `actuator.async_apply(mode, power_w, min_interval_s, direction_delay_s=SET_DIRECTION_DELAY)`
     writes the Solis control entities (charge/discharge enable + power). `ActuatorError` disables
     control. Manual mode (`_manual_command`) overrides the plan until its timeout.

## 5. Fallback strategy (planner override off) — the "shadow" plan

`_plan()` → `propose_shadow_action(...)` (`shadow.py:43`):

1. Reconstruct load-without-battery per phase (`phase + battery_power/3`), compute per-phase
   limits from the fuse limit and `SET_RESERVED_ROOM` headroom
   (`calculate_phase_power_limits`).
2. `plan_battery_dispatch(...)` (`dispatch.py:37`): price-band rules —
   discharge if price ≥ discharge threshold (`stored_value + SET_MIN_EARNINGS`, floored by
   `SET_DISCHARGE_PRICE_ABOVE` and charge price + 0.01) and PV ≤ `SET_SOLAR_BLOCK`;
   charge at max if price ≤ `SET_MAX_CHARGE_PRICE`; charge from PV surplus (export) if exporting.
3. Export-peak check (`should_export_discharge`/`should_export_peak`, `export_peak` module) may
   override to a fixed export discharge.
4. Net-charge check (`plan_net_charge`/`should_net_charge`, `net_charge.py:103`): charge from grid
   now if the cheapest future quarters that fill the headroom clear the margin after round-trip
   losses (solar fill subtracted from headroom).

Published as `shadow_*` sensors; used for control when `SET_PLANNER_OVERRIDE` is off.

## 6. Parameters (settings) the planner uses

| Setting (key) | Default (v0.5.47+) | Used for |
|---|---|---|
| `min_earnings_per_kwh` | 0.10 € | min profit per kWh in plan cycles and discharge threshold |
| `tax_per_kwh` / per-quarter taxes | 0.11 € fallback | export tax in sale price |
| `export_includes_tax` | false | tax 0 when export price includes tax |
| `min_discharge_soc` | 10 % | planning floor + NOM discharge gate |
| `max_charge_price` | 0.15 € | grid-charge band (shadow) + threshold floor |
| `discharge_price_above` | 0.0 € | floor for discharge threshold |
| `reserved_room_w` | 500 W | per-phase headroom (shadow limits) |
| `solar_block_discharge_w` | 10000 W | PV above which shadow discharge is inhibited |
| `pid_kp/ki/kd`, `pid_start/stop_error_w` | 0.5/0/0, 15/8 W | closed loop for NOM modes |
| `min_control_power_w` | 200 W | below this the PID is not started |
| `discharge_offset_w` | 50 W | setpoint shift (export when discharging, import when charging) |
| `direction_delay_s` | 75 s | actuator delay before reversing direction |
| `control_enabled`, `planner_override_enabled` | false / true | master switch / planner-vs-shadow |
| `capacity_correction_enabled` | true | auto-tracked capacity correction factor (switch) |
| `powersave_*` | — | inverter on/off around planned work (uses the plan) |

Constants: `MAX_BATTERY_POWER_W = 10 kW`, `ONE_WAY_EFFICIENCY = 0.97`,
`EXPORT_RESERVE_SOC_PCT = 30`, `MIN_CHARGE_POWER_W = 500`. The usable battery capacity is
configurable (`battery_capacity_kwh`, first field of the config/options flow, default
`DEFAULT_BATTERY_CAPACITY_KWH = 20.48`); the coordinator reads it via
`NexusCoordinator.battery_capacity_kwh` for the tracker and every planner SOC conversion.

## 7. Exposed entities

- `sensor.kelder_nexus_controller_experimenteel_kwartierplan` — state `experimental`/`unavailable`;
  attributes = the full plan dict incl. `slots[]` (per-quarter power/price/source/mode/soc/solar).
- `sensor.kelder_nexus_controller_verwacht_winst_plan` (EUR, state class `measurement`) — the
  current plan's `estimated_profit_eur` as a graphable state; `unknown` when no plan is available.
- `sensor.kelder_nexus_controller_zonne_opbrengstverwachting_nu` / `..._ml_nu` (W) — internal /
  ML prediction for the current quarter (graphable history).
- `sensor.kelder_nexus_controller_verbruiksverwachting_nu` (W) — demand prediction now.
- `shadow_mode` / `shadow_power` / `shadow_reason`, `control_mode` / `control_power` /
  `control_status` — what the strategy proposes vs what is applied.

## 8. Tests map

- `tests/test_quarter_planner.py` — `plan_quarters` cycles/margins/solar, `current_plan_dispatch`
  (NOM caps, export reserve, solar surplus, freshness), `forecast_quarters*`.
- `tests/test_dispatch.py`, `tests/test_control.py` — dispatch rules and PID simulation.
- `tests/test_shadow.py`, `tests/test_net_charge.py`, `tests/test_export_peak.py` — fallback strategy.
- `tests/test_coordinator.py`, `tests/test_powersave.py`, `tests/test_replay.py`, `sim/closed_loop.py` —
  integration, powersave interplay, offline replay.

## 9. Known limitations (as stated in the plan metadata)

Contiguous cycles only; bounded inventory levels; per-slot predicted house demand (NOM gated off where the prediction is missing); solar omitted unless the
ML forecast covers every plan slot; missing forecast tax falls back to `SET_TAX`; estimated
profit excludes the retained current slot; future phase limits may reduce actual power. The
planner functions are pure (no HA calls); all device writes go through the actuator in
`_async_control` only.

## 10. To be implemented — feature specs

### 10.1 Solar source override switch for the planner (internal vs ML) — **IMPLEMENTED** (commit `8dc6c5e`)

Implemented as specced: switch `solar_ml_planner_enabled` (default on), planner input branches in
`_experimental_solar_quarters(now, source)` with `_planner_solar_source()` choosing
`"ml"`/`"internal"`/`"none"`, plan metadata `solar_source`, ML now-sensor independent of the
switch, plan refresh on change. Tests in `tests/test_features.py` (source selection, internal
quarter mapping, ML now-sensor with switch off).

**Original spec:**

**Why:** today the planner takes the ML hourly forecast whenever the ML entities are configured
(`_experimental_solar_quarters`, `coordinator.py:1372`). We want to keep ML as an option but be
able to force the planner onto the *internal* learned forecaster, while **both** predictors keep
being recorded for historical comparison.

**Behavior spec:**

1. New boolean setting `SET_SOLAR_ML_PLANNER` (key e.g. `solar_ml_planner_enabled`), default
   **true** (preserves current behavior: ML is used when configured). Exposed as a normal switch
   entity in `switch.py` (same `_NexusSwitch` pattern as `NexusPlannerSwitch`), with translations
   in `strings.json` / `en.json` / `nl.json`, e.g. NL "Gebruik ML zonne-uurverwachting in planner"
   ("Use ML solar hourly forecast in planner"). Switch ON = ML, OFF = internal.
2. The switch affects **only the planner's solar input** (`_experimental_solar_quarters` and
   therefore `solar_values` / `solar_kwh` in `_async_experimental_quarter_plan`):
   - ON + ML entities configured → current ML path (`hourly_forecast`/`hours` attributes →
     quarter kWh).
   - OFF (or ML not configured) → internal forecaster: map `self.solar_details["slots"]`
     (`pv_w` per quarter start, UTC) to quarter kWh (`pv_w * 0.25 / 1000`), covering today and
     tomorrow like the ML path. If the internal forecaster is disabled (no recorder statistics,
     `_solar_forecast_enabled == False`) or has no slots, solar is omitted from the plan
     (`solar_input = None`, `solar_included: false`) — same as today when ML is missing.
   - Both paths produce the same shape: `dict[UTC quarter start → kWh]`, so nothing downstream
     in `plan_quarters` changes.
3. **Not affected by the switch** (must keep working regardless, so the apexcharts comparison
   stays possible):
   - `solar_forecast_now` sensor (internal, W) — keeps recording the internal current-quarter
     prediction.
   - `solar_ml_forecast_now` sensor (ML, W) — keeps recording the ML current-quarter prediction
     whenever the ML entities are configured, even when the switch is OFF. This sensor is fed in
     `_update_solar_forecast` and must stay independent of the planner source switch.
   - The 24 h internal forecast sensor and its `slots`/`hour_ratio` attributes.
   - `solar_surplus_forecast` (uses the separate `CONF_SOLAR_FORECAST` entity).
4. Observability: add `solar_source: "ml" | "internal" | "none"` to the
   `experimental_quarter_plan` metadata so the plan sensor shows which predictor was used.
5. Changing the switch must trigger a plan refresh: add the new key to the
   `_quarter_refresh_pending` key list in `set_setting()` (`coordinator.py:382`).
6. Edge cases: switch OFF while ML configured → internal used, ML `_nu` sensor still updates;
   switch ON without ML entities → fall back to internal (log once); internal forecaster disabled
   → `solar_source: "none"`, plan proceeds without solar (current behavior).

**Implementation sketch (for the later plan phase):** new const + `SETTING_DEFAULTS` entry in
`const.py`; switch description in `switch.py` + translations; branch in
`_experimental_solar_quarters` (`coordinator.py:1372`) selecting ML vs internal quarters;
`solar_source` in the plan dict (`coordinator.py:1323`); `set_setting` refresh key; leave
`_update_solar_forecast` untouched.

**Tests to add:** planner uses internal slots when switch OFF even with ML entities configured;
uses ML when ON; ML `_nu` sensor still updates when switch OFF; `solar_source` metadata correct;
fallback to internal when ML entities missing; plan refresh triggered on switch change.

### 10.2 New setting sensor: minimum predicted surplus for NOM charge (planner-only) — **IMPLEMENTED** (commit `6dcdbce`)

Implemented as specced: number `nom_charge_min_surplus_w` (W, 0–5000, step 50, default 0),
NL "Minimaal voorspeld zonne-overschot voor NOM-laden (W)"; effective planner threshold
`max(setting, min_control_power_w)`; plan metadata `nom_charge_min_surplus_w`.

**Original spec:**

**Why:** to decide whether a quarter may use NOM charge (charging solar energy into the
battery, `charge_source: "solar"`), the *predicted* solar production minus the *predicted*
complete house usage (house + heatpump) must exceed a threshold. That threshold is
`max(new setting, SET_MIN_CONTROL_POWER)` — i.e. never below the existing
"Minimaal te regelen vermogen (beide richtingen)" (`min_control_power_w`, default 200 W), which
still governs the live PID loop unchanged.

**Sensor definition (this is the part being specced now; planner usage is §10.3, to be discussed):**

1. New number setting `SET_NOM_CHARGE_MIN_SURPLUS_W` (key `nom_charge_min_surplus_w`):
   - unit **W**, range 0–5000, step 50 (same shape as `reserved_room_w`);
   - default / init value **0 W** — the effective threshold is
     `max(0, SET_MIN_CONTROL_POWER)` = `min_control_power_w` (200 W), so a default of 0 simply
     means "no extra margin beyond the minimum control power";
   - entry in `SETTING_DEFAULTS` (`const.py:96`) and a `NexusNumberDescription` in `number.py`
     with `translation_key` = the key, so it appears as a normal config number entity;
   - translations in `strings.json` / `en.json` / `nl.json`, e.g. NL
     "Minimaal voorspeld zonne-overschot voor NOM-laden (W)" (EN "Minimum predicted solar surplus
     for NOM charging (W)");
   - added to the `_quarter_refresh_pending` key list in `set_setting()` (`coordinator.py:382`)
     so changing it re-plans.
2. **Semantics (planner-only):** for each plan slot,
   `predicted_surplus_w(slot) = predicted_solar_w(slot) − predicted_house_w(slot)` where
   - `predicted_solar_w` comes from the planner's selected solar source per §10.1 (ML quarters or
     internal `solar_details` slots, converted to W: quarter kWh × 4000);
   - `predicted_house_w` comes from `self.demand_details["slots"][i]["total_w"]`
     (`demand.py:410` forecast — already the *complete* house usage: baseline + heatpump
     forecast, in W per quarter).
   The slot is eligible for NOM charge only if
   `predicted_surplus_w(slot) > max(SET_NOM_CHARGE_MIN_SURPLUS_W, SET_MIN_CONTROL_POWER)`
   (strictly above).
3. If either prediction is missing for a slot (solar omitted, demand `partial`, ML not
   configured, …) the surplus is unknown → NOM charge is **not** allowed for that slot.
4. The new sensor does **not** change live control: `SET_MIN_CONTROL_POWER` still gates the PID
   in `_async_control` exactly as today; the new setting only feeds the planner.
5. Observability: expose the effective threshold in the `experimental_quarter_plan` metadata,
   e.g. `nom_charge_min_surplus_w = max(new setting, min_control_power_w)`, so the plan sensor
   shows the threshold actually used.

### 10.3 Planner usage of the NOM-charge surplus gate (decided) — **IMPLEMENTED** (commit `6dcdbce`)

Implemented as decided: gate lives in `plan_quarters` (solar surplus energy is 0 for gated
slots, so no `solar_cycle` charge is planned there, including the current quarter);
`current_plan_dispatch` does not re-check it at execution; every plan slot carries
`surplus_forecast_w` (= `predicted_solar_w − predicted_house_w`, `null` when either is
missing). `plan_quarters` takes `house_forecast_w` (per-slot, `None` entry = unknown → gated)
and the effective threshold; the coordinator aligns `demand_details` slots to the price
quarters and adds the slot fields.

**Original spec:**

Decisions (resolving the former open questions):

1. **Enforcement point: `plan_quarters` only, at planning time.** A slot whose predicted surplus
   is not above the threshold can never be part of a `solar_cycle` charge block — the DP simply
   gets no solar-charge option for that slot (equivalently: the solar surplus usable for charging
   in that slot is treated as 0). This includes the currently running quarter, because the gate
   is applied when the plan is generated, before any slot is executed.
2. **No re-validation at execution time.** `current_plan_dispatch`
   (`quarter_planner.py:63`, called from `coordinator.py:2228`) must **not** re-check the
   threshold: it keeps its existing live safety caps (charge ≤ measured surplus, ≤ PV power,
   ≤ limits) but trusts the plan's `charge_source == "solar"` decision as-is. The live
   `SET_MIN_CONTROL_POWER` floor in `_async_control` also stays as-is.
3. **Track the triggering value for debugging/graphing:** every plan slot carries
   `surplus_forecast_w` = `predicted_solar_w − predicted_house_w` for that slot (`null` when
   either prediction is missing). This is the exact value that made the planner choose (or not
   choose) NOM charge for the slot, visible in the `experimenteel_kwartierplan` sensor attributes.

**Implementation sketch:**

- New `plan_quarters` parameters: per-slot house forecast `house_forecast_w: list[float] | None`
  (from `demand_details["slots"][i]["total_w"]`, aligned with the price quarters) and
  `nom_charge_min_surplus_w: float` = the *effective* threshold
  `max(SET_NOM_CHARGE_MIN_SURPLUS_W, SET_MIN_CONTROL_POWER)` computed by the caller.
- Inside `plan_quarters`: per slot compute
  `surplus_w[i] = solar_kwh[i] * 1000 / hours[i] − house_forecast_w[i]` (when both present, else
  `None`); a slot may host solar charging only if `surplus_w[i] is not None and surplus_w[i] >
  nom_charge_min_surplus_w`. Gate the `solar_cycle` branch accordingly (solar surplus energy
  `solar_surplus[index]` treated as 0 for gated slots, so no solar charge power is planned
  there). Grid cycles and discharge are unaffected.
- Coordinator (`_async_experimental_quarter_plan`, `coordinator.py:1204-1365`): build the
  per-slot house forecast list aligned to `forecast` quarters (match `demand_details` slots by
  start time; missing → `None`), pass it plus the effective threshold into `plan_quarters`, and
  add `surplus_forecast_w` to each output slot when building `experimental_quarter_plan["slots"]`.
  Plan metadata already gets `nom_charge_min_surplus_w` (the effective threshold) per §10.2.5.
- `current_plan_dispatch` and `_async_control`: **no changes** for this feature.

**Tests to add:** `plan_quarters` plans no solar charge in slots with surplus ≤ threshold and
solar charge where surplus > threshold; threshold boundary is strict (`>`); missing house or
solar forecast → slot not solar-chargeable; `surplus_forecast_w` present on output slots and
matches solar−house; `current_plan_dispatch` unchanged (still caps at live surplus/PV, no
threshold re-check); effective threshold = max(new setting, min_control_power_w) passed by
coordinator; plan refresh triggered when `nom_charge_min_surplus_w` changes.

### 10.4 New setting sensor: minimum predicted demand for NOM discharge (planner-only) — **IMPLEMENTED** (commit `6dcdbce`)

Implemented as specced: number `nom_discharge_min_demand_w` (W, 0–5000, step 50, default 0), NL
"Minimaal voorspeld huisverbruik voor NOM-ontladen (W)". Below the export reserve the per-slot
`sale_limit` in `plan_quarters` uses `house_forecast_w − solar_w` and is 0 where the predicted
demand is missing or ≤ `max(setting, min_control_power_w)`; the coordinator's `discharge_mode`
annotation uses the per-slot predicted demand + threshold; slots carry `demand_forecast_w`;
plan metadata `nom_discharge_min_demand_w`. No execution-time re-validation.

**Original spec:**

**Why:** mirror of §10.2/§10.3 for the discharge side. NOM discharge delivers power to cover the
house; if the *predicted* house demand for a slot is too small, the delivered power would be
below what the inverter can regulate, so NOM discharge should not be planned there. The planner
input is `max(new setting, SET_MIN_CONTROL_POWER)` — never below the existing
"Minimaal te regelen vermogen (beide richtingen)" (`min_control_power_w`, default 200 W).

**Sensor definition:**

1. New number setting `SET_NOM_DISCHARGE_MIN_DEMAND_W` (key `nom_discharge_min_demand_w`):
   - unit **W**, range 0–5000, step 50;
   - default / init value **0 W** — same reasoning as §10.2: the effective threshold is
     `max(0, SET_MIN_CONTROL_POWER)` = 200 W, i.e. no extra margin by default;
   - entry in `SETTING_DEFAULTS` (`const.py:96`) and a `NexusNumberDescription` in `number.py`
     (`translation_key` = key);
   - translations in `strings.json` / `en.json` / `nl.json`, e.g. NL
     "Minimaal voorspeld huisverbruik voor NOM-ontladen (W)" (EN "Minimum predicted house demand
     for NOM discharge (W)");
   - added to the `_quarter_refresh_pending` key list in `set_setting()` (`coordinator.py:382`).
2. **Semantics (planner-only):** for each plan slot, a slot is eligible for NOM discharge
   (`discharge_mode == "nom"`) only if
   `predicted_house_w(slot) > max(SET_NOM_DISCHARGE_MIN_DEMAND_W, SET_MIN_CONTROL_POWER)`
   (strictly above), where `predicted_house_w(slot)` = `demand_details["slots"][i]["total_w"]`
   (complete house usage incl. heatpump, W per quarter). If the demand prediction is missing for
   a slot → NOM discharge is **not** allowed for that slot (export-mode discharge is unaffected).
3. **Same enforcement rules as §10.3:** enforced in `plan_quarters` at planning time only
   (including the currently running quarter); `current_plan_dispatch` does **not** re-check the
   threshold at execution (it keeps its live caps: NOM discharge ≤ measured demand, ≤ limits);
   the live `SET_MIN_CONTROL_POWER` PID floor is unchanged.
4. **Planner mechanics:**
   - `plan_quarters` reuses the per-slot `house_forecast_w` list from §10.3 and gets
     `nom_discharge_min_demand_w` (effective threshold, computed by the caller). The per-slot
     `sale_limit` (discharge cap below the export reserve) switches from the constant
     `house_load_w` to the per-slot forecast: `sale_limit[i] = max(0, house_forecast_w[i] −
     solar_w[i])`, and is 0 for slots where `house_forecast_w[i] ≤ threshold` (no NOM discharge
     planned there). Discharge above the export reserve (export mode) is not gated.
   - Coordinator slot annotation (`coordinator.py:1366-1381`) uses the per-slot predicted demand:
     `discharge_mode = "nom" if 0 < power_w <= demand_forecast_w and demand_forecast_w >
     threshold else "export" if power_w > 0 else "none"`.
   - Every plan slot additionally carries `demand_forecast_w` (per-slot predicted house demand,
     `null` when missing) next to `surplus_forecast_w` from §10.3, so the value that triggered
     (or blocked) NOM discharge is visible in the plan sensor attributes for debugging/graphing.
   - Plan metadata gets `nom_discharge_min_demand_w` = effective threshold.
5. `current_plan_dispatch` and `_async_control`: **no changes** for this feature.

**Tests to add:** slots with predicted demand ≤ threshold get no NOM discharge (sale_limit 0),
slots above get NOM discharge capped at predicted demand − solar; strict boundary (`>`);
missing demand forecast → no NOM discharge but export unaffected; `demand_forecast_w` on output
slots; `current_plan_dispatch` unchanged; effective threshold = max(new, min_control_power_w);
refresh on setting change.

### 10.5 Expose the five planner actions per slot (`action` field) — **IMPLEMENTED**

**Why:** the planner already distinguishes the five actions per slot, but split across fields
(`power_w` sign, `charge_source`, `discharge_mode`). For visualization (planner overview card)
each slot needs one explicit action label.

**Implemented (commit `70818bf`):** `slot_action(power_w, charge_source, discharge_mode)`
in `quarter_planner.py` maps a slot to `"idle" | "discharge" | "nom_discharge" | "charge" |
"nom_charge"`; the coordinator sets `slot["action"]` on every plan slot (including the active
one) after `discharge_mode` is annotated. So `experimenteel_kwartierplan` attributes
`slots[].action` is directly usable in apexcharts `data_generator` filters, e.g.
`slots.filter(s => s.action === 'nom_discharge').map(s => [new Date(s.start).getTime(), s.power_w])`.

**Tests:** `tests/test_quarter_planner.py::test_slot_action_maps_the_five_planner_actions` and
`test_plan_slots_carry_the_action_field`.

### 10.6 Peak-first peak planner as a second candidate (hybrid: best of both) — **IMPLEMENTED** (commit `c1b094f`)

**Why:** the DP in `plan_quarters` only expresses *contiguous cycles* — one charge block
immediately feeding one discharge block that returns to the same inventory level. It cannot
express "charge fully at the cheapest hours, then discharge part at the morning peak and the
rest at the evening peak" (one charge feeding two discharge blocks), nor "feed one peak from
two separate cheap charge moments". With volatile prices (e.g. negative night prices) that
restriction costs real money: the observed plan charged only ~7.7 kWh at the night trough
(~35.0 c) because the morning sell block (~3 quarters) capped the cycle's stored energy, and
charged the remaining ~11 kWh at midday (~38.5 c) instead — worth roughly +0.3–0.8 €/day, and
much more when night prices are negative.

**Requested search (user):** find the highest peaks (tracking 3 is enough), for each peak scan
the *whole* earlier period for the cheapest charge moments (respecting room in storage), allow
several charge moments per peak, then move to the next peak.

**Spec:**

1. New pure peak planner (nested in `plan_quarters` or separate module), same inputs as the DP:
   - **Peak seeds**: local maxima of the export sale price `price_i − tax_i` (a seed must beat
     its left neighbour and not lose to its right neighbour), taken in descending price order with
     pairwise separation ≥ `max(4, count // 10)` slots, up to `MAX_PEAK_SEEDS = 3` seeds; stop
     early when `sale_price − min(purchase price) < min_profit` (nothing profitable left).
   - **Peak window**: around each seed, expand contiguously while
     `sale_price_j ≥ max(sale_price_seed − min_profit, min_price + min_profit)` and the slot is
     not already used.
   - **Processing order**: the peak loop runs twice — seeds chronologically and seeds by
     descending price — and the attempt with the higher profit wins.
   - **Per peak**: desired discharge = per-slot `min(max_power_w, sale_cap)` over the window,
     where `sale_cap` = `max_power_w` above the export reserve, else the NOM gate
     (`house_w − solar_w`, 0 when unknown or ≤ `nom_discharge_min_demand_w`) — same as the DP's
     `sale_limit`. Available stored energy = SOC-above-`min_soc` at the window start (existing
     inventory counts only when `initial_value_eur_per_kwh` is given, at cost `initial_value`).
   - **Sourcing**: the remaining energy is charged at the cheapest slots *before the window*,
     scanning the whole earlier period: grid charge at slot s costs `price_s` per AC kWh (cap
     `max_power_w × h_s`), solar surplus at slot s costs `price_s − tax_s` (cap
     `solar_surplus_s`, already NOM-gated). Opportunities are sorted by cost; each tentative
     charge recomputes the forward SOC series and is kept only if SOC stays ≤ 100 % (room
     check at that slot). One source kind per slot (`grid` or `solar`), never mixed.
   - **Discharge**: candidates are the window slots sorted by price descending, capped by the
     sellable energy (existing inventory plus the free room above the current SOC, so with no
     `initial_value` existing inventory is not sold); a shrink-to-fit loop drops the
     lowest-priced sale while the margin fails or the SOC bounds would be violated. Charges are
     clamped so the full forward SOC tail stays ≤ 100 %; committed peaks must keep the whole
     series within `[min_soc, 100]`.
   - **Margin filter**: per peak, `gain / sold ≥ min_profit` with
     `gain = Σ sale_price_j × AC_j − (existing_used × initial_value + Σ charge AC × cost)`;
     if it fails, the whole peak (its discharges and its sourced charges) is reverted.
   - **Profit** (for comparison with the DP) uses the same global accounting:
     `Σ sale×sold − Σ purchase×bought − initial_value × max(0, initial_soc − final_soc)`.
2. **Hybrid**: `plan_quarters` computes the DP as today *and* the peak candidate, and returns
   the one with the higher `profit_eur`. `QuarterPlan` gains a `strategy: str = "dp"` field
   (`"dp"` or `"peak"`); the coordinator publishes it as `planner_strategy` in the
   `experimental_quarter_plan` metadata and adjusts the `limitations` text accordingly.
3. No changes to `current_plan_dispatch`, `_planner_action`, or the coordinator's slot
   annotation: the peak output uses the same `power_w` / `charge_source` / `soc_pct` shape.
4. Work stays far below `MAX_PLANNER_WORK` (peak is O(peaks × count²)).

**Tests to add:** synthetic night-trough + two-peak scenario where one full cheap charge feeds
both peaks (peak beats DP, `strategy == "peak"`, SOC within bounds, profit matches a
hand-computed value); one peak fed from two charge blocks because the cheapest block is too
short; margin filter rejects an unprofitable peak; NOM sale cap below the export reserve is
respected; a case where the DP still wins (`strategy == "dp"`); reproduction of the live plan
data showing the peak profit ≥ DP profit.

### 10.7 Terminal slot of a goal-reaching block runs at max power (full charge/discharge) — **IMPLEMENTED** (commit `0fea3c3`)

**Why:** the planner sizes a charge/discharge block so the model SOC lands *exactly* on its
target, which often leaves the last quarter at reduced power (observed: 9650 W charge, 9079 W
discharge). With per-phase limits and real efficiency differing from the 97 % model, the actual
delivered energy can fall short and the battery ends below 100 % / above min SOC. The user wants
the last quarter of a block whose target is 100 % (charge) or min SOC (discharge) to run at
**max power (10 kW)** — the inverter/BMS protection prevents over charge/discharge, and commanding
max gives the best guarantee of reaching the goal.

**Spec:**

1. In `plan_quarters`, after the DP/peak winner is chosen and before the SOC series is computed,
   scan the power blocks (maximal contiguous runs of same-sign non-zero power):
   - **Grid charge block** (`charge_source == "grid"`) whose block-end SOC is ≥ 100 − 1e-6:
     raise the **last** slot's power to `-max_power_w`. Solar (NOM) charge blocks are untouched
     (they are surplus-capped at execution).
   - **Discharge block** whose block-end SOC is ≤ min_soc + 1e-6: raise the last slot's power to
     the slot's sale cap — `max_power_w` when the SOC at that slot is at/above the export reserve
     (export mode), else the NOM gate (`house_w − solar_w`, 0 when unknown or ≤
     `nom_discharge_min_demand_w`) — but only if that exceeds the planned power.
   - The raise is **energy-preserving**: the extra energy at the last slot is moved from the
     first slot(s) of the same block, so the whole SOC series and `profit_eur` are unchanged; if
     the block's own energy is too small to reach max power at the last slot, it is raised as
     far as that energy allows.
2. No clamp changes in the final SOC loop: terminal blocks already end exactly on their target,
   so the energy-preserving rebalance keeps every SOC bound invariant.
3. No changes to `current_plan_dispatch` / `_async_control`: live caps (SOC gates, phase limits,
   10 kW, NOM demand/surplus caps) still apply at execution.

**Tests to add:** a charge block ending at 100 % has its last slot at −10 kW while earlier slots
keep their power and the SOC series is unchanged; a discharge block ending at min SOC has its
last slot at the export cap (10 kW above reserve); below the reserve the boost is capped at the
NOM gate (house − solar), not 10 kW; solar charge blocks are not boosted; non-terminal blocks
are unchanged; the randomized SOC/energy property test applies the same clamp.

### 10.8 Planner house load fully from the demand forecast; retire the daytime-average sensor — **IMPLEMENTED** (commit `bb98580`)

**Finding (verified in code):** the NOM gates already use the per-slot demand forecast
(`house_forecast_w` from `demand_details["slots"][i]["total_w"]`): the solar-surplus charge gate,
the below-reserve `sale_limit`, the peak `sale_cap_at`, and the slot annotation. But the constant
daytime average `tracker.state.avg_daytime_load_w` (sensor **Gemiddeld verbruik overdag**) is still
used for:

1. DP profit accounting: `sale_price()` / `purchase_price()` in `quarter_planner.py` compute the
   export share from `house_load_w`, not from the per-slot `house_w[i]`.
2. Peak profit accounting: `slot_sale_price()` uses `house_load_w`.
3. The active (in-progress) quarter's NOM caps in `_async_experimental_quarter_plan`
   (`coordinator.py:1306/1322`) use `house_load`, not the current slot's predicted demand.
4. Fallback value for slots whose prediction is missing, and for the whole plan when the demand
   model is absent (`planner_house_w = None` → every slot gets the constant with gates *on*).
5. Plan metadata `house_load_w` and the "constant load" limitation text.
6. The **Expected solar surplus** sensor: `solar_surplus_kwh(forecast_kwh, avg_daytime_load_w, hours)`.
7. The sensor itself (`data["avg_daytime_load"]`, const wiring, live `update_load_average`).

**Spec:**

1. `plan_quarters`: use per-slot `house_w[index]` everywhere — `sale_price` (block-aggregated
   export share when `solar_kwh is None`, per-slot otherwise), `purchase_price`, peak
   `slot_sale_price`. `house_load_w` stays only as the fallback *value* for slots with unknown
   prediction (`house_known=False`, gates already off); default 0.0 → export share 1 (conservative).
2. Coordinator `_async_experimental_quarter_plan`: always pass `house_forecast_w` (aligned list,
   `None` = unknown); remove the `planner_house_w = None` fallback to the constant. No demand model
   → every slot unknown → NOM gates off plan-wide, conservative accounting. Active-slot caps use
   `house_forecast_w[0]` (predicted demand now; `None` → 0). Drop `house_load_w=` from the
   `plan_quarters` call. Metadata: remove `house_load_w`; limitations text no longer says
   "constant load" but "per-slot predicted house demand; NOM gated off where the prediction is
   missing".
3. **Expected solar surplus** (`_read_solar`): predicted house energy over the daylight window is
   summed from `demand_details` slots (`house_energy_kwh(slots, window_start, window_end)` in
   `solar.py`, 15-min slots, overlap-weighted); the effective average `house_kwh*1000/hours` feeds
   the unchanged `solar_surplus_kwh`. Window = [now, next_setting] when the sun is up, else
   [next_rising, next_setting]. No demand slots → `None` (as today when the average was unset).
4. Remove the **Gemiddeld verbruik overdag** sensor and all machinery: `avg_daytime_load` entries
   in `SENSOR_ENTITIES` / `ENTITY_LABELS` / `ENTITY_PRECISION` (const.py), `strings.json`,
   `translations/en.json`, `translations/nl.json`; `data["avg_daytime_load"]` and the live
   `update_load_average` update in `coordinator.py` (incl. `_last_time`); the
   `TrackerState.avg_daytime_load_w` field (`state_from_dict` already ignores unknown stored keys);
   `update_load_average`, `LOAD_AVERAGE_TAU_S`, `DAYTIME_PV_W` in `solar.py`.
   Note: the live dashboard view "Nexus", entities card "Nexus Controller", references
   `sensor.kelder_nexus_controller_gemiddeld_verbruik_overdag` once — that row shows
   "unavailable" until removed from the card.
5. `current_plan_dispatch` / `_async_control`: unchanged (live caps only).

**Tests:** `sale_price` / `purchase_price` / peak profit change when `house_forecast_w` varies
with `house_load_w` fixed (per-slot used; the constant only fills unknown slots); unknown slots →
export share 1 (fallback 0) and gates off; coordinator always passes the demand list and uses
`house_forecast_w[0]` for the active-slot caps; metadata has no `house_load_w`; `house_energy_kwh`
overlap math; `_read_solar` surplus from demand slots; `avg_daytime_load` gone from
`ENTITY_LABELS`/translations and `update_load_average` removed; existing
`plan_quarters(house_load_w=...)` tests keep passing (param = fallback only).

### 10.9 Quote change on the active quarter drops the commitment and replans — **IMPLEMENTED** (commit `a81301c`)

**Bug (reported by user):** toggling **Teruglevering vergoed incl. belasting** off (the 2027 mode)
made the quarter plan sensor go `unavailable` and stay that way: the retained active slot (and
every future slot of the previous plan, plus `_quarter_commitment`) carried the old tax quote
(`0.0`), so the quote-mismatch check in `_async_experimental_quarter_plan` bailed out on every
replan — including after each quarter rollover — until the switch was toggled back. The
apexcharts planner card shows "Loading..." while the sensor is unavailable, so the dashboard
appeared stuck.

**Fix:** on a price/tax quote mismatch the stale commitment is dropped (`active = None`,
`_quarter_commitment = None`) and a fresh plan is generated against the current forecast, so a
new plan (possibly all-idle, i.e. a flat line) is published immediately. Execution safety is
unchanged: `_planner_action` still requires the live price to equal the slot's quoted price
(else `planner_price_mismatch` → idle) and validates slot quotes against the current forecast.

**Tests:** `test_export_tax_switch_replans_instead_of_staying_unavailable` (toggle mid-quarter
and after rollover), updated `test_replanning_keeps_active_quarter_and_projects_its_soc`.

### 10.10 Battery capacity configurable as the first config field (default 20.48 kWh) — **IMPLEMENTED**

**Why:** the 20 kWh Nexus module is nominally 20.48 kWh, and other configurations exist (up to
~25–35 kWh). The planner converts between SOC and energy with the capacity, so a wrong value
makes full charge/discharge blocks end short of their SOC target (e.g. a planned 100 % ending
at 95 %). Making the capacity configurable doubles as a manual "correction factor": a slightly
lower value makes the planner reach its SOC targets with less real energy.

**Implemented:** new config-entry field `battery_capacity_kwh` (`CONF_BATTERY_CAPACITY`), the
**first** field of the user step and the options flow (`config_flow.py::_config_schema`), range
1–100 kWh, default `DEFAULT_BATTERY_CAPACITY_KWH = 20.48` (replaces the constant
`BATTERY_CAPACITY_KWH = 20.8`). The coordinator exposes it as
`NexusCoordinator.battery_capacity_kwh` (options override data, fallback = default, same
`_number()` pattern as `fuse_limit_amps`) and uses it for the `BatteryTracker`, the active-slot
SOC projection, `plan_quarters(capacity_kwh=...)` and the shadow dispatch settings. Options
changes reload the integration, so the tracker and planner pick up a new value immediately.
Translations in `strings.json` / `en.json` / `nl.json` (config + options steps).

**Tests:** `tests/test_battery_capacity.py` (first schema field, default 20.48, range validation,
options-over-data precedence, fallback on missing/garbage) and `battery_capacity_kwh` added to
the required translation keys in `tests/test_manifest.py`.

### 10.11 Auto-tracked capacity correction factor with toggle (default on) — **IMPLEMENTED**

**Why:** a planned full charge can end below 100 % (or a full discharge above min SOC) because
the real delivered energy differs from the 97 %-efficiency model (BMS taper near full, real
capacity vs configured). §10.10 made the capacity configurable; this section adds an
automatically tracked correction on top of it.

**Mechanism:**

- When a plan slot for the running quarter is committed (`_quarter_commitment`), the coordinator
  records `_slot_soc_track = {"start", "soc_start"}`. When the next plan finds the committed
  quarter has rolled over, `_update_capacity_factor()` computes the sample
  `actual ΔSOC / predicted ΔSOC` for that slot (`_capacity_factor_sample`), skipping slots with
  planned power < 500 W, predicted ΔSOC < 0.5 %, or no real movement (control off / manual), and
  clamping each sample to [0.5, 1.5]. Samples fold into an EMA
  (`CAPACITY_CORRECTION_ALPHA = 0.3`), clamped to `[CAPACITY_FACTOR_MIN, CAPACITY_FACTOR_MAX]` =
  [0.8, 1.25].
- Effective planning capacity = `battery_capacity_kwh / factor` — an undershoot (factor < 1)
  makes the planner command *more* energy for the same SOC target, which is exactly what a
  "configure the battery a little higher" manual correction does. The factor is persisted in
  the tracker store (`capacity_factor` key in `_tracker_data()`; `state_from_dict` ignores it)
  and reapplied to `tracker.capacity_kwh` on load.
- `NexusCoordinator.effective_capacity_kwh` is used everywhere the capacity matters: the
  `BatteryTracker`, the active-slot SOC projection, `plan_quarters(capacity_kwh=...)` and the
  shadow dispatch settings. Plan metadata exposes `battery_capacity_kwh`,
  `capacity_correction_factor` (null when disabled) and `effective_capacity_kwh`.
- Toggle: switch `capacity_correction_enabled` (`SET_CAPACITY_CORRECTION`, default **true**,
  `NexusCapacityCorrectionSwitch` in `switch.py`, translations in strings/en/nl). When off,
  sampling is skipped and the effective capacity equals the configured capacity. Changing the
  switch sets `_quarter_refresh_pending` in `set_setting()` so the plan regenerates.

**Tests:** `tests/test_battery_capacity.py` — default on, sample gating/clamping, EMA update and
clamps via `_update_capacity_factor`, skip cases (quarter still running, track mismatch,
correction off, control off), `effective_capacity_kwh` enabled/disabled/clamped,
`_tracker_data` persistence, `set_setting` replan trigger, switch toggle.

### 10.12 Export-includes-tax switch flips off automatically once on 2027-01-01 — **IMPLEMENTED**

**Why:** from 1 January 2027, energy delivered to the grid is no longer paid including tax,
so `export_includes_tax` must go off. The user wants a one-time automatic flip on that date
without having to remember it, while keeping manual control (e.g. to test the 2026 rules).

**Implemented:** `EXPORT_TAX_AUTO_OFF_DATE = datetime(2027, 1, 1)` (const.py). Every control
refresh (`_async_compute`) calls `_maybe_auto_disable_export_tax(now)`, which compares `now`
against local midnight 2027-01-01 in the HA configured time zone. Once the date is reached it
sets the persisted flag `export_tax_auto_off_done` (stored in the tracker store via
`_tracker_data()`, loaded in `async_setup`) and — only if the switch is currently on — calls
`set_setting(SET_EXPORT_INCLUDES_TAX, False)` (which also triggers a replan via
`_quarter_refresh_pending`) and raises a persistent notification. The flag makes the flip
one-time: if the switch was already off on 2027-01-01 the flag is still set (no notification),
and any later manual change of the switch is never overridden.

**Tests:** `tests/test_switch.py` — untouched before 2027, flips once on 2027-01-01 (replan +
notification + persisted flag), idempotent afterwards (manual re-enable stays), already-off
marks done without notification, local-midnight semantics with Europe/Amsterdam,
`_tracker_data` carries the flag.

### 10.13 Replay investigation: does freezing the next N hours improve plan-vs-actual? — **INVESTIGATED, NOT IMPLEMENTED**

**Question (user):** plans are recalculated every 5 min and change shortly before a quarter
executes; the first plan (e.g. from SOC 10 %) seemed better than the final result. Would locking
the next 2–3 h of the plan (except NOM charge, whose solar prediction varies) improve what is
actually delivered?

**Method:** new offline tool `sim/planner_replay.py` replays an exported history window
(`sensor.solis_battery_power_net`, `sensor.nexus_controller_elektriciteitsprijs`,
`..._batterijlaadniveau_soc` + the Zonneplan quarter-hour forecast + current settings/solar/
demand snapshots): it re-runs `plan_quarters` every 5 (or 15) min with the actual SOC at each
tick, exactly like the coordinator, and compares per quarter the initial plan, the plan in
effect at quarter start, freeze-H variants (H ∈ {0.5, 1, 2, 3} h, solar-charge slots exempt) and
the actual integrated battery power. Run over the last 20 h (2026-12-03, 81 quarters, 183
replans).

**Findings:**

- Plan churn is real (50/81 quarters changed planned power between replans), but the *initial*
  and *final* block energies are nearly identical — the plan is stable in block terms; what
  changes is the intra-block power split as fresh SOC arrives.
- Late replans are mostly **beneficial**: near 100 % SOC the plan reduced charge power
  (−10000 → −5314 → −1648 → 0 W over the last hour) and matched the actual BMS taper
  (−5311/−7554/−3646/−835/−630 W) well; freezing locked in the pre-taper −9680/−10000 W.
- Mean |planned − actual| W over active quarters: no freeze **2986**, freeze 0.5 h 3168,
  1 h 3708, 2 h 4254, 3 h 4190 — every freeze horizon made it worse in this window.
- The observed "planned 10 kW, delivered less" quarters (e.g. 06:45: planned 10000 W, actual
  8510 W) are live execution caps (phase/DLB/BMS limits applied in `current_plan_dispatch`),
  not plan instability — freezing the plan cannot fix those; the §10.11 capacity correction
  covers the resulting energy shortfall.

**Decision:** do not freeze the next 2–3 h; the existing active-quarter commitment
(`_quarter_commitment`) is the right scope. `sim/planner_replay.py --freeze ...` remains
available to re-test this on future windows.

### 10.14 Rename "greedy" strategy label to "peak" — **IMPLEMENTED**

`planner_strategy` in the plan metadata is now `"dp"` or `"peak"` (was `"greedy"`);
`MAX_GREEDY_PEAKS` → `MAX_PEAK_SEEDS`, `greedy_plan` → `peak_plan`, and the docs/README wording
("peak-first search"). Tests updated (`test_peak_*`).

### 10.15 Freeze the next N non-NOM quarters on replan — **IMPLEMENTED**

**Why:** replans every 5 min used to commit only the *running* quarter
(`_quarter_commitment`); every future slot was re-optimized from scratch. Observed failure
(2026-12-03 16:00 UTC): the peak planner won a late replan and inserted a grid charge of
−9062 W at 16:00 (price 1.1646) to top up before the evening peak — its per-peak *blended*
margin passed because the cheap stored inventory dominates `gain/sold`, while the marginal
round trip (1.2556 − 1.1646/0.97² ≈ 0.02) is below `min_earnings`. The DP rejects that cycle;
peak accepted it, and the 7.7 kW charge executed for the full quarter (raised the stored value
0.7534 → 0.7963). Offline replay over the last 20 h (`sim/planner_replay.py
--freeze-exempt nom`): planned P&L at actual prices was 11.98 € for the live (unfrozen) final
plan vs 16.85 € for the initial plan, 19.34 € with a 2 h freeze and 24.25 € with 3 h; the 16:00
slot goes from −9062 W to 0 W under either freeze.

**Behavior:**

1. New number setting `SET_PLAN_FREEZE_QUARTERS` (`plan_freeze_quarters`, 0–48, default **12**
   = 3 h; 0 = only the running quarter, the old behavior). Changing it triggers a replan
   (`set_setting`).
2. In `_async_experimental_quarter_plan`, the previous plan's slots (plus `_quarter_commitment`)
   are matched to the next `N` price quarters by `forecast_start`. The frozen prefix keeps the
   first quarters up to the first slot that is missing, has a changed price/tax quote
   (§10.9 semantics: replan from there), or — beyond the running quarter — is not a discharge
   (see §10.19: `charge_source == "solar"`, `discharge_mode == "nom"`, or `power_w <= 0` all
   end the prefix). The running quarter itself is always committed as before, even if
   NOM. If the previous plan's `minimum_earnings_eur_kwh` differs from the current setting,
   the freeze is reduced to the running quarter.
3. Frozen slots are published unchanged (power/source/mode kept; quotes refreshed to the
   current forecast, SOC projected through them with the live limits and NOM caps as before);
   `plan_quarters` only plans the quarters beyond the frozen prefix, starting from the
   projected SOC. Plan metadata gains `plan_freeze_quarters`; the `limitations` text mentions
   the freeze.
4. `_planner_action` / `current_plan_dispatch` / `_async_control`: no changes — frozen slots
   are ordinary plan slots, validated per sample as usual.

**Tests:** `tests/test_quarter_planner.py::test_freeze_*` — prefix kept, stops at NOM slot,
dropped on quote mismatch, 0/missing = running quarter only, reduced on min-earnings change.
Replay: `sim/planner_replay.py --freeze-exempt nom` (exempts all NOM blocks, not only NOM
charge, from the freeze emulation).

### 10.16 Price-aware export below the export reserve (2027 mode) — **IMPLEMENTED**

**Why:** when the export price does not include tax (2027 rules), the export reserve is 30 %
and below it the planner used to cap discharge at the NOM gate (`house − solar`): export was
forbidden outright. During an exceptional price peak (2026-12-03, prices > 1.15 €/kWh for
hours) NOM alone cannot absorb the whole battery, so the energy below the reserve either
idled or was exported much later at lower prices — even though the peak's net sale price
(price − tax ≈ 1.05–1.15) still cleared the stored value + margin by a wide margin. Replay of
that day in 2027 mode showed the planner correctly *not* charging at 16:00 UTC (the tax makes
the round trip unprofitable, unlike in 2026 mode where the peak strategy inserted −9062 W), but
it stopped discharging at the 30 % reserve instead of emptying the battery through the peak.

**Behavior:**

1. `plan_quarters` computes a floor `export_floor = initial_value_eur_per_kwh +
   min_profit_eur_per_kwh` (the stored value plus the minimum margin; `None` when no stored
   value is given → below-reserve export stays forbidden, previous behavior). A slot whose
   **net sale price `price − export_tax ≥ export_floor`** may export at full power even below
   the export reserve. The rule is self-limiting: in normal 2027 operation the taxed sale price
   (e.g. 0.39 at an evening price of 0.50) stays below the floor (~0.88), so the reserve
   still protects self-consumption; only extreme peaks clear it. To keep the DP's work
   bounded, only the top `max(4, count // 20)` qualifying slots by net sale price are
   eligible. Applied in the DP's `sale_limit`, the peak planner's `sale_cap_at`, and the
   §10.7 terminal-slot boost. `QuarterPlan` exposes the floor as
   `export_floor_eur_per_kwh`.
2. The coordinator annotates every plan slot (frozen slots included, using the current quotes)
   with `export_below_reserve_ok = (price_eur_kwh − export_tax_eur_kwh ≥ export_floor)` and
   publishes `export_below_reserve_floor_eur_kwh` in the plan metadata. The freeze-window SOC
   projection clamps such frozen export slots at `min_soc` instead of the reserve.
3. Execution (`current_plan_dispatch`): `discharge_mode == "export"` dispatches when
   `SOC > export_reserve` as before, **or** when the slot carries
   `export_below_reserve_ok: true` and `SOC > min_soc`. The flag is the planner's decision
   (planning-time economics); execution only re-checks the hard SOC floor.
4. The per-cycle margin filters are unchanged: a below-reserve export still has to clear
   `min_profit` against the energy's cost in the DP/peak accounting, so the relaxation cannot
   trigger loss-making sales.

**Tests:** `tests/test_quarter_planner.py` — `test_export_below_reserve_allowed_when_net_sale_clears_floor`
(allowed / blocked / boundary `==`), `test_export_below_reserve_needs_a_stored_value`,
`test_dispatch_allows_export_below_reserve_only_with_flag`,
`test_coordinator_marks_slots_eligible_for_below_reserve_export`; updated
`test_peak_respects_nom_sale_cap_below_export_reserve`,
`test_terminal_discharge_below_reserve_stays_nom_capped`,
`test_nom_discharge_gate_blocks_sale_at_or_below_min_demand`,
`test_diagnostic_planner_uses_conditional_export_reserve` and the randomized reserve
invariant to use a floor above the sale price (NOM path preserved).

### 10.17 Peak planner rejects charge sources that cannot clear the peak margin — **IMPLEMENTED**

**Why:** the peak planner's per-peak acceptance is a *blended* margin (`gain / sold ≥
min_profit`), where `sold` includes cheap existing inventory. A loss-making marginal charge
(e.g. 2026-12-03 16:00 UTC: grid charge at 1.165 €/kWh to serve a peak selling at
1.256 − 0.11 tax = 1.145, round trip ≈ −0.09 €/kWh) can hide behind that cheap inventory and
pass the blended check — the exact mechanism behind the −9062 W charge of §10.15. §10.16 made
it worse in 2027 mode, because below-reserve export gives the peak more sellable energy and
thus more dilution.

**Behavior:** when sourcing a peak, charge opportunities whose cost exceeds
`(full_price[seed] − min_profit) × efficiency²` are skipped — a necessary condition for the
marginal round trip (buy at `cost`, sell at the peak's own sale price, losing `η²`) to clear
the margin. Cheap charge moments (night troughs, solar surplus) are unaffected. The DP path
already rejected such cycles on its own; with this filter the peak candidate no longer wins
by inserting them, so at the 2026-12-03 16:00 UTC tick both 2026 and 2027 modes plan 0 W there
and discharge 16:15–17:30 at full power instead.

**Tests:** `tests/test_quarter_planner.py::test_peak_planner_rejects_charges_that_cannot_clear_the_peak_margin`
(loss-making charge idle, cheap charge still sourced).

### 10.18 Sensor with the expected profit of the current plan — **IMPLEMENTED**

**Why:** the planner already computes `estimated_profit_eur` for the published quarter plan, but
only as an attribute of `experimenteel_kwartierplan` (not recorded in history by the recorder,
because large attributes are stripped). A dedicated numeric sensor makes the expected profit
graphable over time (apexcharts / HA history).

**Behavior:**

1. New diagnostic sensor `planned_profit` (`sensor.kelder_nexus_controller_verwacht_winst_plan`),
   unit `EUR`, `suggested_display_precision` 3, `state_class: measurement` (added to
   `MEASUREMENT_KEYS`), wired through `SENSOR_ENTITIES` / `ENTITY_LABELS` / `ENTITY_PRECISION`
   (const.py) and `SENSORS` (sensor.py); translations in `strings.json` / `en.json` / `nl.json`
   ("Expected plan profit" / "Verwachte winst plan").
2. The coordinator publishes `data["planned_profit"] = experimental_quarter_plan["estimated_profit_eur"]`
   on every refresh (from the latest published plan) and right after each replan; when the plan is
   unavailable the value is `None` (sensor state `unknown`).
3. The value is the planner's own profit estimate (sale revenue net of export tax minus purchase
   cost minus stored value of sold inventory, over the whole forecast horizon, frozen prefix
   excluded as documented in `limitations`) — not a realized P&L; `earned_today` remains the
   realized figure.

**Tests:** `tests/test_quarter_planner.py::test_coordinator_publishes_planned_profit_sensor_value`;
`tests/test_manifest.py` asserts the `planned_profit` translation key in en/nl.

### 10.19 Freeze only discharge slots beyond the running quarter — **IMPLEMENTED**

**Why (user theory, confirmed by replay):** §10.15 froze *all* non-NOM slots in the window,
including charge and idle slots. A discharge is backed by energy already stored (or an
earlier charge), so it stays valid across replans — but a charge block's size depends on the
actual SOC at that time, and idle slots block new opportunities. Observed failure (night
2026-12-03→04): after a manual drain (~19:45–19:58 UTC, SOC → ~8 %) the frozen prefix kept
the cheap early-morning slots (04:30–05:45 UTC, 0.43–0.50 €/kWh) locked as idle, so the planner
could only append work beyond the 3 h freeze window and topped up at 06:00–06:45 UTC
(0.55–0.88 €/kWh), ending at 89 % instead of charging cheaply to 100 %.

**Behavior:** in the freeze loop of `_async_experimental_quarter_plan`, beyond the running
quarter (`index > 0`) the frozen prefix now also ends at the first slot with
`power_w <= 0` (idle or charge), in addition to the existing breaks (missing slot, changed
price/tax quote, NOM block). Only positive-power discharge slots (`discharge_mode`
`"export"`; NOM already breaks) are kept frozen. The running quarter itself is still always
committed as before, whatever its action. Loss-making charge blocks are already rejected at
planning time by §10.17 (peak marginal-charge filter) and the DP margin filter, so freezing
future charge slots is no longer needed to prevent them.

**Tests:** `tests/test_quarter_planner.py` — `test_freeze_window_stops_at_charge_slot_beyond_running_quarter`,
`test_freeze_window_stops_at_idle_slot_beyond_running_quarter`,
`test_freeze_window_keeps_discharge_chain_beyond_running_quarter` (plus the existing
`test_freeze_*` suite, which uses discharge slots and still passes unchanged).

### 10.20 Replay investigation: does the replan interval (5 vs 10 vs 15 min) change the plan? — **INVESTIGATED**

**Question (user):** the planner replans every 5 min (`EXPERIMENTAL_PLAN_INTERVAL_S = 300`) —
is that too much? Replay the last 2 days locally with 5, 10 and 15 min intervals (15 min ticking
2 min before the end of each quarter, i.e. at :13/:28/:43/:58), in parallel, and compare the
plan each variant has in effect at every quarter start.

**Method:** new offline tool `sim/plan_interval_replay.py`. Unlike `sim/planner_replay.py`
(which calls `plan_quarters` directly) it calls the real
`NexusCoordinator._async_experimental_quarter_plan` per tick, so the running-quarter
commitment and the §10.15/§10.19 freeze window are replayed faithfully. Each variant runs in
its own process (`ProcessPoolExecutor`). Trace = 48 h of exported history (2026-12-02 07:43Z →
2026-12-04 07:43Z: battery power, price, SOC, stored value; the history API returns at most
~24 h per query, so fetch consecutive 24 h windows and merge). Caveats: within the window the
*actual* price curve is used as the forecast (perfect foresight — biases all variants equally,
so the between-variant comparison stays valid), and solar/demand are approximated by tiling
the current 24 h snapshots over the window.

```
python sim/plan_interval_replay.py --trace <dir> --hours 48 --intervals 300 600 900 --offsets 0 0 780
```

**Findings (48 h, 193 quarters, 420/210/140 replans):**

- 29/193 quarters (15 %) had a *different* planned power at quarter start between variants,
  max |ΔP| ≈ 9.4 kW on a single quarter — but the differences are almost all intra-block
  power splits (same charge/discharge block, different per-quarter split, e.g. the
  2026-12-03 03:15–06:00 night-charge block), not different block structure.
- Total estimated profit at the end of the window is virtually identical:
  5 min **6.357 €**, 10 min **6.357 €**, 15 min@:13 **6.399 €**.
- The 2026-12-04 04:30–05:30 cheap slots (0.43–0.50 €/kWh) show the §10.19 effect: with the
  fixed discharge-only freeze the 5-min variant plans charging there (−3 to −5 kW), while
  the live run (v0.8.2, stale freeze) delivered 0 W.
- mean |planned − actual| per variant (2397 / 2115 / 2290 W over ~55 active quarters) is
  dominated by live execution caps (phase/BMS), not by the interval — differences between
  variants are noise.

**Decision (revised in §10.21):** per-quarter planning (900 s) — see §10.21.
`sim/plan_interval_replay.py` remains available to re-test on future windows.

### 10.21 Replan interval as a setting; default per-quarter (900 s, tick 2 min before quarter end) — **IMPLEMENTED**

**Why (user preference, backed by §10.20):** the §10.20 replay showed the interval barely
changes the block structure or the total estimated profit (6.357/6.357/6.399 € over 48 h for
5/10/15 min), but per-quarter values differed in 29/193 quarters — and the freshest SOC is
known right before a quarter starts. The user prefers planning once per quarter (tick 2 min
before the end of the quarter, :13/:28/:43/:58), with immediate replans on input changes.

**Behavior:**

1. New number setting `SET_PLAN_INTERVAL_S` (`plan_interval_s`, 60–900 s, step 60, default
   **900**), translations in strings/en/nl; added to the `_quarter_refresh_pending` key list in
   `set_setting()`, so changing it replans immediately (the input-change trigger the user asked
   about already exists for all planner-relevant settings).
2. `_schedule_experimental_quarter_plan` no longer uses a fixed 300 s monotonic interval. Ticks
   are **aligned to the wall clock**: every `interval` seconds, ticking `PLAN_TICK_BEFORE_END_S =
   120` s before each interval boundary (`phase = (interval − 120) % interval`; for 900 s that
   is :13/:28/:43/:58). The next tick is stored in `_quarter_next_tick`. While no plan is
   available (`_quarter_status != "experimental"`) it still retries every
   `EXPERIMENTAL_PLAN_RETRY_S = 30` s. `_quarter_refresh_pending` (set by `set_setting()` for
   planner-relevant inputs) bypasses the alignment and replans at once.
3. The execution-time staleness gate in `_planner_action` scales with the interval:
   plan age ≤ `plan_interval_s + 60` s (was fixed 360 s; default now 960 s).
4. The replay tool `sim/plan_interval_replay.py` emulates the same alignment (`--offsets`),
   so intervals can be compared with identical tick phases.

**Tests:** `test_diagnostic_planning_ticks_on_wall_clock_aligned_interval` (tick at :13,
no tick at :12:59, pending bypass, next tick :28), `test_plan_age_limit_follows_plan_interval_setting`
(960 s boundary at default), updated `test_diagnostic_planning_runs_every_five_minutes` →
aligned-tick semantics, updated `test_enabling_planner_requests_immediate_recalculation`,
`test_coordinator_rejects_stale_plan_and_changed_current_price` (explicit 300 s interval).

### 10.22 Debug snapshot "click" switch + graphable planned-power sensor — **IMPLEMENTED**

**Why (user question):** someone else installs the integration and claims the planner is
inefficient. What data do we need from their HA, and can a "click" entity fetch the last X
hours into standard HA history so the user can view/export it? Answer: the recorder only
keeps *states* in history (large attributes like plan slots and the Zonneplan forecast are
stripped), so two complementary pieces:

1. **Graphable/exportable right away:** new numeric sensor `planned_power_now` (W,
   `state_class: measurement`) — the planned power of the currently running quarter,
   published on every replan. Together with the existing `control_power` / `control_mode` /
   `planned_profit` sensors this gives the plan-vs-actual comparison in standard HA history
   (graphable, exportable via Developer Tools → Statistics / history download).
2. **One-shot export bundle:** switch `debug_snapshot` ("Maak debug-snapshot") + number
   `debug_snapshot_hours` (1–336 h, default **48**). Turning the switch on fetches recorder
   history (`get_significant_states`) for all configured input/actuator entities and all
   `sensor/number/switch.kelder_nexus_controller_*` entities over the window, plus current
   states (live attributes included), the price-forecast attribute, settings and plan
   metadata, and writes **one fixed-name file**, `www/nexus_controller_debug/nexus_controller_debug.tgz`
   (overwritten on every click, so nothing accumulates; the extracted files are also kept
   in the fixed-name `latest/` dir next to it for direct `--trace` use). The tgz contains
   `history_raw.json` + `forecast_now.json` + `states.json` in the exact trace format of
   `sim/planner_replay.py` / `sim/plan_interval_replay.py`, a per-quarter `quarters.csv`,
   and a README. A persistent notification (fixed id, updated in place) carries a
   **direct download link to the tgz**: `/local/nexus_controller_debug/nexus_controller_debug.tgz`
   (§10.24: HA serves files under `/config/www` but does not list directories, so the link
   points at the file itself). §10.25: the notification link is an **absolute URL to a
   token-gated download view** — see §10.25.

### 10.25 Clickable absolute download link via a token-gated API view — **IMPLEMENTED**

**Why (user feedback):** the tgz downloads fine with a plain GET (verified against the live
server: `200`, `application/gzip`, valid tar.gz), but the markdown link in the persistent
notification did not work for the user — HA frontends do not reliably make *relative* links
in notifications clickable, and `/local/...` may require an authenticated session on other
installs.

**Behavior:**

1. New `HomeAssistantView` `NexusDebugSnapshotView` (`debug_view.py`), registered per config
   entry in `__init__.py`: `GET /api/nexus_controller/debug_snapshot?token=<token>` with
   `requires_auth = False`, serving `www/nexus_controller_debug/nexus_controller_debug.tgz`
   as an attachment. The token is a fresh `secrets.token_hex(16)` per snapshot (stored on
   the coordinator as `_debug_snapshot_token`, compared with `hmac.compare_digest`); a
   wrong/missing token or a missing file returns 404, and each new snapshot invalidates the
   previous link.
2. The notification message now contains the **absolute** URL
   `<external-or-internal-url>/api/nexus_controller/debug_snapshot?token=...`
   (`get_url(hass, prefer_external=True)` with fallback), so it is clickable from any client
   and downloads the tgz directly. The `/local/...` copy remains on disk for the frontend.

**Tests:** `test_debug_snapshot_download_view_is_token_gated` (404 without/with wrong
token, 200 + attachment headers with the right token), notification-link assertions updated
to the API URL.

**Tests:** `tests/test_debug_snapshot.py` — `planned_power_now` published with the plan and
`None` without; snapshot writes all files (history series, settings, plan_meta, CSV,
README) plus the fixed-name tgz and raises the notification with the direct tgz link; the
switch triggers `async_debug_snapshot` and reads off again.

### 10.24 Debug snapshot as one fixed-name tgz with a direct download link — **IMPLEMENTED**

**Why (user feedback after testing the §10.22 snapshot):** (1) one file is more convenient
for debugging/sharing than a directory — a `.tgz` works well; (2) per-timestamp directories
accumulate and need manual cleanup — use one fixed file name, overwritten each time; (3) HA
serves files under `/config/www` (`/local/...`) but does not render directory listings, so
the notification must link the **file itself**, as a complete download link.

**Behavior:** `async_debug_snapshot` now writes `www/nexus_controller_debug/nexus_controller_debug.tgz`
(tar.gz containing `history_raw.json`, `forecast_now.json`, `states.json`, `quarters.csv`,
README.txt; the extracted copy is kept in the fixed-name `latest/` dir for direct
`--trace` use). The persistent notification uses the fixed id `nexus_controller_debug_snapshot`
(so repeated snapshots update one notification) and its message links directly to
`/local/nexus_controller_debug/nexus_controller_debug.tgz`, which the browser downloads
on click.

### 10.23 Goal-reaching terminal slots run at max power outright (no energy-preserving rebalance) — **IMPLEMENTED**

**Why (user):** §10.7 boosted the last slot of a block ending at 100 % (charge) or min SOC
(discharge) to max power, but *energy-preserving*: the extra energy was moved from the first
slots of the block, and for a **single-slot** block the boost did not fire at all (`end >
index` was required). Observed: a one-quarter discharge to 10 % planned at e.g. 800 W instead
of 10 kW. The user's rule: if a quarter's target is 10 % after discharge or 100 % after
charge, the power should be max — regardless of how much energy is in the battery; the
BMS/execution SOC gates do the fine-tuning.

**Behavior (`quarter_planner.py::boost_terminal_slots`):**

1. The terminal slot of a goal-reaching block — grid charge block with block-end SOC ≥
   100 − 1e-6, or any discharge block with block-end SOC ≤ min_soc + 1e-6 — is now set to
   the target power **outright**: `-max_power_w` for charge, the sale cap for discharge
   (`max_power_w` above the export reserve or with `export_below_reserve_ok`, else the NOM
   gate `house − solar`, 0 when unknown). Single-slot blocks included. Solar (NOM) charge
   blocks are still not boosted.
2. No energy is moved from earlier slots of the block anymore. The running stored energy is
   clamped at the goal **only at the boosted terminal slot** (`boosted[end]` → 100 % for
   charge, min_soc for discharge) in the final SOC loop, so the published `soc_pct` series
   stays within bounds and still equals the energy integral of the (clamped) powers; an
   initial SOC below min_soc is untouched.
3. `profit_eur` is computed before the boost, so it is unchanged by the max-power command.
   `current_plan_dispatch` / `_async_control` are unchanged: live SOC gates and caps still
   apply at execution.

**Tests:** updated `test_terminal_*`, `test_tax_losses_and_reserve_bound_the_plan`,
below-minimum and partial-quarter tests to the new expectations (terminal slot at max,
SOC clamped at the goal, profit unchanged); the randomized property tests now mirror the
terminal-slot clamp when recomputing the SOC integral.

### 10.26 Front-load charging: goal-reaching charge blocks at max power for the whole block + DP tie-break for earliest placement — **IMPLEMENTED**

**Why (user, after replaying the night of 2026-12-07):** from ~10 % SOC the planner should
charge to 100 % inside the cheap window, but the observed plan charged 02:05–02:30,
idled 02:30–04:00, then trickled 04:00–06:45 at 6.5–9.6 kW (dips to 0.5–2 kW) and only
reached 100 % at ~07:10 (all times local). The user's rule: **prefer charging earlier over
later**, so that if 100 % is not reached in time, a top-up can still happen later in the
window at still-relatively-cheap prices. (The replay also showed the plan itself — not DLB —
caused the idle gap and the trickle; a per-phase cap on L3 only reduced the actual power
briefly at the very end, 06:05–06:20.)

**Behavior (`quarter_planner.py`):**

1. `boost_terminal_slots` (§10.23) now sets a **grid charge block that ends at ≥ 100 % to
   `-max_power_w` for every slot of the block** (single-slot blocks included), not only the
   terminal slot. The whole profitable block is therefore charged at max power as early as
   the block starts; the running stored energy is clamped at 100 % for every boosted slot in
   the final SOC loop (`boosted[i]`), so the published `soc_pct` stays within bounds.
   Discharge blocks keep the §10.23 terminal-only boost; solar (NOM) charge blocks are still
   not boosted. `profit_eur` is still computed before the boost.
2. New DP tie-break (§10.26): among cycles with (near-)equal profit the DP prefers charge
   blocks that **start earlier and are shorter** (higher power):
   `profit += 1e-9 * (2*count - buy_start - buy_count)`. The bonus is orders of magnitude
   below any real profit difference, so it only breaks ties — the min-profit gate still uses
   the real gain, and a genuinely cheaper later window still wins. The peak-first strategy
   is unchanged; on equal profit the DP (now front-loaded) wins over peak because the peak
   comparison keeps its 1e-9 threshold.

**Tests:** `test_goal_charge_block_runs_whole_block_at_max_power` (whole goal block at
−10 kW, SOC clamps at 100 %, later idle stretch stays idle),
`test_frontload_tiebreak_prefers_earliest_shortest_charge_block` (flat prices → earliest,
shortest block), `test_frontload_tiebreak_does_not_override_real_price_difference`
(cheaper later window still wins).

### 10.27 Notification offers the snapshot as bare clickable/copyable absolute URLs + /local/ fallback — **IMPLEMENTED**

**Why (user + community thread "Best method to offer a file for download from the UI?",
community.home-assistant.io/t/386916):** the token-gated link in the notification was not
downloadable from the user's client — markdown `[url](url)` links are not rendered/clickable
everywhere (e.g. companion app notifications). The thread's accepted answer: serve the file
from `/config/www` and link the plain `/local/...` URL, which HA's webserver serves directly.

**Verified live (2026-12-07, v0.8.10):** both URLs answer 200 `application/gzip` (valid tgz,
1.29 MB) with a plain unauthenticated GET —
`https://www.meuleman.eu/api/nexus_controller/debug_snapshot?token=<per-snapshot>`
(sends `Content-Disposition: attachment`) and
`https://www.meuleman.eu/local/nexus_controller_debug/nexus_controller_debug.tgz`
(static view, no auth needed here); a wrong token gives 404.

**Behavior (`coordinator.py::async_debug_snapshot`, §10.27):** the persistent notification
message now contains, on separate lines: a markdown link `[Debug-snapshot downloaden (tgz)](<api
token url>)`, the bare token URL (`Link: <url>`), and the bare `/local/` file URL
(`Of direct via /local: <url>`). Bare absolute URLs are auto-linkified by the HA frontend
(markdown/GFM) and the companion app, and remain copyable where markdown is not rendered.
The token still rotates per snapshot; the download view (`debug_view.py`, §10.25) is unchanged.

**Tests:** `test_debug_snapshot_writes_single_tgz_and_notification` extended to assert the
markdown link, the bare token URL and the `/local/` fallback URL are all in the message.

### 10.28 Front-load willingness: charge as early as possible, accept up to 0.01 €/kWh loss, prefer max power — **IMPLEMENTED**

**Why (user, morning of 2026-12-08):** the heat pump switched on in the morning and DLB capped
the battery charge power (plan said −10000 W, the controller could only deliver ~6.1 kW,
status `rate_limited`). Because the planner had spread the charge over scattered "cheapest"
slots (02:45, 04:00, 05:00, 06:00 UTC), the DLB cap pushed the remaining charge into the
expensive hours (06:00–06:30 UTC at 0.32–0.40 €/kWh) instead of finishing inside the cheap
window. User's rule: pick charge moments **as early as possible**, even accepting up to
**1 cent/kWh loss**, and prefer **more charge power** at those moments; the planner should
assume max power is not always available (DLB), which front-loading handles by keeping any
shortfall inside the early window.

**Behavior (`quarter_planner.py`):**

1. DP: cycles are compared on `gain − frontload_penalty`, where the penalty is
   `0.01 €/kWh × lateness × bought_kwh` and lateness is the mean slot index of the charge
   block normalized to the pre-sell window (`sell_start`). So a charge block is moved earlier
   whenever the real price sacrifice is ≤ 0.01 €/kWh; a genuinely cheaper (> 1 cent) later
   window still wins. The **min-profit gate still uses the real gain** — an actually
   loss-making cycle is never planned. The tiny §10.26 tie-break (earlier + shorter block)
   remains for exact ties. Reported `profit_eur` is the **real** profit (tracked in a parallel
   `real_profit` table); only the comparison uses the adjusted value, including the
   DP-vs-peak choice.
2. Peak-first search: charge opportunities are sorted by *effective* cost
   `real_cost + 0.01 €/kWh × index/seed` (lateness within the pre-peak window), so the sold
   energy is sourced from the earliest slots unless a later slot is more than 1 cent/kWh
   cheaper. Real costs stay in the accounting and margin gates.
3. Chosen slots run at **max power** (§10.26 whole-block boost for goal-reaching blocks;
   the peak search fills each picked slot up to `max_power_w`).

**Verified by replay** of the 2026-12-08 morning inputs: at 02:30Z (SOC 20 %) the plan now
charges −10000 W from 02:30 on (02:30, 02:45, 03:00, 03:15 partial) and reaches 100 % by
05:00Z (06:00 local), instead of scattering charge until 06:00Z; the 06:00Z charge at the
rising price is gone.

**Tests:** `test_frontload_accepts_up_to_one_cent_loss_for_earlier_charging` (0.3 cent later
window loses to the front), `test_frontload_rejects_more_than_one_cent_loss` (2 cents later
window wins), `test_peak_planner_frontloads_within_one_cent`,
`test_peak_planner_takes_later_window_beyond_one_cent`.

### 10.30 Fixed manual charge/discharge block via input numbers + cancel button — **IMPLEMENTED**

**Why (user):** for experimenting and for expected price rises (e.g. fill the battery at
night), a manual plan must be insertable and cancellable, and the planner must never
interfere with it.

**Behavior:**

1. Six number entities define at most one charge and one discharge block each:
   `manual_plan_{charge,discharge}_{hour,minute,quarters}`. The minute is snapped to
   00/15/30/45 (number step 15, and clamped again in the coordinator); `quarters = 0`
   means no block of that direction. Entering a new block of the same direction replaces
   the old one; a charge and a discharge block may coexist (on overlap the charge wins).
2. The block starts at the next occurrence of the given local time (today if still ahead
   of the current quarter, otherwise tomorrow). The switch `manual_plan_repeat`
   (default **off**) decides what happens then: off = one-shot — the start is anchored
   (persisted in the store as `manual_plan_anchors`) when the block is first seen, the
   block fires once, and is consumed after its window has passed (changing the block
   re-anchors it); on = the block repeats daily until cancelled or replaced.
   A button `manual_plan_cancel` resets all six numbers to 0 and clears the anchors
   (cancel all).
3. In `_async_experimental_quarter_plan` every plan slot inside a manual block is forced
   to max power — charge as grid charge (`power_w = -10000`, `charge_source = "grid"`),
   discharge as export (`power_w = +10000`, `discharge_mode = "export"`,
   `export_below_reserve_ok = true`, still bounded by the minimum SOC at execution via
   `current_plan_dispatch`). The freeze/annotation logic skips re-deriving the mode for
   these slots, the predicted SOC trajectory is recomputed over the overridden powers,
   and the active blocks are exposed in the plan attribute `manual_plan_blocks`. Any
   change of the six numbers triggers an immediate replan.

**Tests:** `tests/test_manual_plan.py`.

### 10.31 Quarter planner is the only strategy — fallback "shadow" strategy and Planner switch removed — **IMPLEMENTED** (v0.9.0)

**Why (user, 2026-12-12):** only the quarter planner should remain; the planner must no longer
be switchable off, and all fallback code (and its sensors/settings) is removed.

**Removed:**

- Switch `planner_override_enabled` (`NexusPlannerSwitch`, `SET_PLANNER_OVERRIDE`,
  `async_set_planner_override`); `_async_control` always uses `_planner_action` when no manual
  override is running.
- Modules `shadow.py`, `net_charge.py` (deleted); `dispatch.py` reduced to `DispatchPlan`/
  `DispatchMode`; `control.py` lost `simulate_dispatch_cycle`; `charging.py` lost
  `plan_net_charge` (kept `inverter_efficiency`); sim harness `sim/replay.py`,
  `sim/closed_loop.py`, `sim/build_trace.py` deleted (planner replays stay).
- Coordinator: `_plan()`, `_shadow_settings()`, `_discharge_threshold()` and the
  `shadow_mode`/`shadow_power`/`shadow_reason`/`discharge_threshold` data keys gone.
- Settings/numbers: `max_charge_price`, `discharge_price_above`, `solar_block_discharge_w`
  (+ legacy seeds `charge_price_below`/`discharge_price_above`); constants
  `MIN_CHARGE_POWER_W`, `ROUND_TRIP_EFFICIENCY`.
- Sensors: `shadow_mode`, `shadow_power`, `shadow_reason`, `discharge_threshold`.
- Tests of the removed modules deleted; planner/control/powersave tests adapted.

The planner, manual override switches, manual plan blocks (§10.30), PID control for NOM
slots, powersave and all diagnostics remain unchanged.

### 10.32 EPEX (tax-free) price = net price / 1.21 BTW − energy tax; tax fallback default 0.09 — **IMPLEMENTED** (v0.9.1)

**Why (user, 2026-12-12):** with "export incl. tax" off (the 2027 rule), export and solar
surplus are valued at the EPEX price. The Zonneplan sensor delivers a net price where
`(epex + energy_tax) * 1.21 (BTW) = net price` — tax on tax. So the EPEX price is
`price / 1.21 − tax`, where `tax` is the delta of the with/without-tax prices in the
forecast (that derivation was already correct), or the configured fallback tax sensor
when the forecast reveals no tax. The fallback default `tax_per_kwh` changed 0.11 →
**0.09 EUR/kWh** (the 2027 default).

**Behavior:** `utils.epex_price(price, tax)` computes `price / 1.21 − tax`
(`VAT_MULTIPLIER = 1.21` in const.py). Used for:

- the `price_tax_free` sensor (now the true EPEX price),
- the tracker's export price when `export_includes_tax` is off,
- the planner: `coordinator.export_deduction(price, tax) = price − epex` is passed as the
  per-slot `export_tax_eur_kwh`, so the planner's sale price `price − tax` equals the EPEX
  price. `_planner_action` validates quotes with the same transformation, so plan slots and
  live quotes stay comparable. The `tax_used` sensor still shows the raw energy tax.

**Tests:** `test_epex_price_divides_out_vat_then_subtracts_tax`,
`test_export_deduction_makes_price_minus_deduction_equal_epex`,
`test_tax_fallback_default_is_nine_cent_2027` (tests/test_features.py); planner fixtures
updated to effective deductions.

### 10.33 Regression scenario: 2027 tariffs (EPEX export) with a fixed demand profile — **IMPLEMENTED** (v0.9.2)

User scenario (2026-12-12), now a permanent test (`tests/test_scenario_2027.py`): no solar,
energy tax fixed at 0.09 EUR/kWh + 21 % BTW, hourly net prices 0-5h 0.15 / 6-9h 0.30 /
10-14h 0.16 / 15-17h 0.20 / 18-21h 0.90 / 22-23h 0.22 EUR/kWh repeated over two days
(192 quarters; the planner caps at 200), house demand 1 kW 06:00-23:00 (2 kW 18:00-20:00),
300 W at night, start SOC 30 %, min SOC 10 %, export reserve 30 %, min earnings 0.06.
The planner sees the effective deduction so sale price = EPEX (price/1.21 - 0.09).

Expected shape (asserted): charging only in the cheap 0.15/0.16 blocks at max power
(front-loaded), discharging only at the 0.30/0.90 blocks, SOC within [10, 100] %,
profit > 15 EUR/2 days; one-day horizon additionally discharges below the 30 % reserve
down to 10 % at the 0.90 peak (§10.16), 10 kW from 18:00-19:30 and 2 kW NOM at 19:45.

### 10.34 Demand/heat-pump forecast horizon extended 24 h → 48 h — **IMPLEMENTED** (v0.9.3)

**Why (user, 2027-01-01):** in 2027 mode only NOM discharge is allowed below the export
reserve, and NOM needs a *predicted* house demand per slot. The demand forecast covered
only 96 quarters (24 h) while the price forecast covers ~33 h, so the expensive evening of
tomorrow was invisible to the planner and no NOM discharge (nor the matching charge) was
planned there.

**Behavior:** `DemandHistory.forecast()` now returns 192 future quarters (48 h); the
per-quarter profile lookup is time-of-day based, so day-after-tomorrow works the same as
today. Where the weather temperature forecast does not reach, `total_w` stays null
(unknown → NOM gates off for that slot, as before). Sensor names updated to
"… next 48 hours" (demand + heat pump; solar forecast stays 24 h). The planner's
`house_forecast_w` now covers the whole price horizon.

**Tests:** `tests/test_demand.py` slot-count and kWh-total expectations updated to 192.

### 10.35 Charge up to the export reserve (30 %) as a safety margin in 2027 mode — **IMPLEMENTED** (v0.9.4)

**Why (user, 2027-01-01):** with "Teruglevering vergoed incl. belasting" off (2027 mode)
the live plan started at 11 % SOC and only charged a little, because the deficit was
counted against the 10 % minimum only. The user expects the planner to charge towards
the 30 % export reserve as a safety margin, so the high-price NOM window (e.g.
15:30-17:00) can be served.

**Behavior:** `plan_quarters()` accepts `replenish_to_soc_pct` (validated to
[min_soc, 100]). The coordinator passes the export reserve (30 %) when
`export_includes_tax` is off, else `None` (legacy: deficit only to min SOC). The
safety top-up stays a real cost in `real_profit` (reported profit can go negative when
it is included), but is excluded from the min-profit margin gate in reserve mode so it
never blocks a profitable round trip. While the reserve top-up is pending
(deficit > 0), stored value is not sold off below the reserve.

**Tests:** `tests/test_scenario_2027.py` — top-up on a profitable peak, blocked
stored-value sale while in deficit vs legacy `None`, and validation errors.

### 10.36 Per-quarter marginal planning replaces block-profit DP — **IMPLEMENTED** (v0.9.5)

**Why (user, 2027-01-01):** the DP maximized the *total* profit of contiguous
charge/discharge blocks, so with a flat high-price plateau it concentrated the limited
energy in the single best block (17:00-18:00) instead of NOM-discharging across the
whole window, and it used only one charge dip. The user wants per-quarter decisions on
the price per kWh: charge in every qualifying dip (blocks need not be contiguous) and
NOM-discharge in each quarter that clears the margin, with surplus from earlier
charge blocks carried over via the SOC.

**Behavior:** new `plan_quarters_marginal()` (strategy "marginal"), now called by the
coordinator instead of the DP. Per quarter, chronologically:
- discharge when `sale price (blended NOM/export) - average stored cost >= min profit`,
  at the best-margin power among the full cap and the NOM demand cap; below the export
  reserve only NOM demand unless export below reserve is allowed (§10.16);
- charge when the safety top-up to the reserve is pending (§10.35) or the best later
  sale price clears `purchase price / efficiency + min profit`; charge power is capped
  by the energy still sellable later at a clearing price (or by headroom when buying
  cheaper than the average stored cost).

Live 2027-01-01 result: charge in the 16:30 top-up and the 03:30-04:45 night dip, then
NOM discharge per quarter 15:30-18:15 exactly at the predicted house-demand cap.

**Tests:** `tests/test_scenario_2027.py::test_2027_marginal_planner_charges_both_dips_and_nom_discharges_whole_plateau`;
coordinator tests updated to marginal expectations.

### 10.36.1 Discharge margin gate uses the cheapest stored cost layer — **IMPLEMENTED** (v0.9.6)

**Why (user, 2027-01-01):** with the blended average stored cost, an expensive safety
top-up charge (or frozen charge slots) dragged the average up so the per-kWh margin
gate failed on most of the high-price plateau — only one discharge quarter was planned.
The user compares a discharge quarter against *a* charge block, i.e. the cheapest one.

**Behavior:** `plan_quarters_marginal` now tracks cost layers (kWh, EUR/kWh) and
discharges from the cheapest layer first; the margin gate uses the cheapest layer cost.
Reported profit still uses the real layer costs drawn.

### 10.36.2 Safety top-up waits for a below-average price — **IMPLEMENTED** (v0.9.7)

**Why (user, 2027-01-01):** with battery control off the plan showed charge cycles in
expensive evening hours (~0.25 EUR/kWh): the §10.35 reserve top-up charged at any
price. A safety margin should not be bought in an expensive hour while a cheaper dip
is still coming.

**Behavior:** in `plan_quarters_marginal`, the top-up below min SOC remains a hard
floor (any price, 2027 mode only), but the top-up from min SOC up to the reserve only
charges in quarters priced at or below the remaining-horizon average.

### 10.36.3 No discharge below the export reserve unless the §10.16 floor clears — **IMPLEMENTED** (v0.9.8)

**Why (user, 2027-01-01):** the plan showed NOM discharge blocks in the current evening
window (17:45-19:15) draining the battery to 10 % at ~0.25 EUR/kWh. Below the export
reserve, NOM discharge was still allowed whenever house demand covered it; the user
expects the reserve to hold unless the price really clears stored value + min profit.

**Behavior:** in `plan_quarters_marginal`, below the export reserve the discharge cap is
0 unless `price - tax >= initial_value + min_profit` (§10.16 floor). Also fixed the
charge cap to `reserve + sellable` (was `max(...)`), so dips charge enough to serve the
plateau above the reserve instead of stopping exactly at the reserve.

### 10.36.4 Charge only at a running price minimum; reserve topped up at the end — **IMPLEMENTED** (v0.9.9)

**Why (user, 2027-01-01):** the plan showed unnecessarily early charge moments while
later electricity was much cheaper, and charged to 100 % only to discharge down to
~59 %. The 30 % reserve is better topped up at the END of the horizon.

**Behavior:** in `plan_quarters_marginal` a quarter qualifies for charging only when no
strictly cheaper quarter remains in the horizon (`prices[i] <= min(prices[i+1:])`),
so charging shifts to the cheapest (usually later) dips; the soft reserve top-up
uses the same rule, so the 30 % is reached at the end. Discharge energy is additionally
clamped so a slot never crosses below the reserve unless the §10.16 floor clears.

### 10.36.5 The export reserve is a target, not a hard floor — **IMPLEMENTED** (v0.9.10)

**Why (user, 2027-01-01):** a reserve that can never be touched keeps stored energy at
a price that may stay too high; the 30 % should exist to absorb EXTRA consumption.
Simulation on the live 2027-01-01 data: with 2x house demand during the plateau the
planner now uses the reserve down to the 10 % min SOC (NOM discharge at the demand cap
every quarter); with 1x demand it goes to ~10.2 % as well because the per-kWh margin
clears.

**Behavior:** in `plan_quarters_marginal`, below the reserve NOM discharge is allowed
(capped by house demand minus solar) when the sale margin over the cheapest stored
layer clears min profit; export below the reserve stays gated by the §10.16 floor.
The 30 % remains the charge target (topped up at the cheapest end-of-horizon quarters).

### 10.36.6 Reserve target is reached at the discharge→charge transition, not at the horizon end — **IMPLEMENTED** (v0.9.11)

**Why (user, 2027-01-01):** the plan added a charge target at the END of the horizon so
30 % was reached again — not intended. The 30 % target should be reached when the plan
switches from discharge to charge.

**Behavior:** in `plan_quarters_marginal` the soft top-up to the reserve only fires
when the previous slot discharged (discharge→charge transition); there is no
end-of-horizon top-up anymore. Live 2027-01-01 simulation: with 2x demand the plateau
discharge runs down to ~16 % and the following charge restores towards 30 % at that
transition; without extra demand no artificial end charge happens.

### 10.36.7 Transition top-up only at a running price minimum — **IMPLEMENTED** (v0.9.12)

**Why (user, 2027-01-01):** the live plan flapped at the end (charge 19:45 -> discharge
20:00 -> charge 20:15 to 30 %) because the discharge->charge transition top-up also fired
at non-cheap quarters (~0.245). The top-up should only happen at a genuinely cheap moment.

**Behavior:** the soft reserve top-up at the discharge->charge transition additionally
requires the quarter to be a running price minimum (`prices[i] <= min(prices[i+1:])`),
so no more charge/discharge flapping at mediocre prices.

### 10.36.8 End-of-horizon reserve target at near-minimum prices + local sim tool — **IMPLEMENTED** (v0.9.13)

**Why (user, 2027-01-01):** after §10.36.6/7 the plan could end at ~10 % SOC because the
transition top-up required a strict running minimum and none remained after the last
discharge. The 30 % target should be reached at the end, but only at cheap quarters.

**Behavior:** the soft reserve top-up uses `prices[i] <= min(prices[i+1:]) + 0.02`,
so the last few near-minimum quarters can charge up to the 30 % target without an
expensive end charge. New local tool `tools/simulate_plan.py` runs the marginal planner
on live HA data and writes a graph (price/epex, house demand + plan power, SOC with
reserve lines) plus a per-quarter table.

### 10.36.9 Anti-churn: no discharge below the last charge price — **IMPLEMENTED** (v0.9.15)

**Why (user, 2027-01-01):** the plan charged at 03:30 (running minimum) and immediately
discharged again from 03:45 at a lower price, because the margin gate compared against
the old cheap initial layer instead of the energy just charged.

**Behavior:** a quarter never discharges at a per-kWh sale price below the price of the
most recent charge (`last_charge_price / efficiency`). Live 2027-01-01 simulation: no
more night churn; charging in the cheap dips, NOM discharge only across the afternoon/
evening plateau at the house-demand cap, final SOC exactly 30 %.

### 10.36.10 Cost basis = max(cheapest layer, last charge price) — **IMPLEMENTED** (v0.9.16)

**Why (user, 2027-01-01):** at the end of the plan a charge and discharge alternated
shortly after each other (19:30 discharge -> 19:45 charge to 30% -> 20:00 discharge ->
20:15 charge), because the margin gate only looked at the cheapest stored layer.

**Behavior:** the discharge margin is now `sale - max(cheapest stored layer, last
charge price / efficiency)`, so no discharge happens at prices around the reserve top-up
anymore. Live simulation: discharge phase ends cleanly, no flapping, final SOC 35.7 %.

### 10.36.11 NOM discharge is NOT capped by the predicted house demand — **IMPLEMENTED** (v0.9.17)

**Why (user, 2027-01-02):** NOM was capped at the forecast house power per quarter.
"NOM is NOM" — if the house uses more at some point that is fine (that is what the 30 %
reserve is for, and deviations average out). A planned plain export at a mixed NOM/export
slot looked strange.

**Behavior:** the discharge cap is always max power (energy-limited); the per-kWh margin
gate values NOM at the full tariff (no export discount on the gate; profit accounting
still uses the blended price), so discharge self-regulates by price. Anti-churn: no
discharge in a quarter right after a charge quarter unless the sale also clears that
charge price + min profit.

### 10.36.12 Export is gated on the blended sale price; NOM slots follow live demand — **IMPLEMENTED** (v0.9.18)

**Why (user, 2027-01-02):** the plan showed full 10 kW export discharge at 16:15-17:30
while the house only needed ~2-3 kW — no NOM at all, estimated profit negative. The
discharge gate compared the FULL tariff against the cost basis for the WHOLE discharge
power, so the export part (valued at the epex price, ~0.12 EUR/kWh) was approved at a
loss whenever the full price cleared cost + min profit.

**Behavior:** per quarter two candidates are evaluated against
`cost_basis = max(cheapest stored layer, last charge price / efficiency)`
(§10.36.10):

- export candidate at full power, gated on the pure EPEX price
  (`price - tax`) — the marginal kWh beyond the house demand is exported at epex,
  so a blended average must not approve a small loss-making export share;
- NOM candidate at the predicted house demand, gated on the full tariff.

Export wins when the epex margin clears min profit (it also covers the house); a
candidate whose export share is zero is labelled `nom`. Otherwise NOM is planned at the
predicted demand when the full tariff clears cost + min profit. At execution a `nom`
slot discharges the LIVE house demand (not capped by the planned/forecast power, §10.36.11),
so "NOM is NOM" holds in reality. Live 2027-01-02 simulation: 16:45-18:15 NOM discharge
at exactly the forecast demand (2.1-3.4 kW) instead of 10 kW export; no more loss-making
export blocks.

### 10.36.13 Discharge only near the best remaining price — **IMPLEMENTED** (v0.9.21)

**Why (user, 2027-01-02):** the marginal planner discharged in every quarter that
cleared cost + min profit, so a block started at 14:15 (0.28) even though 0.31-0.33
was still coming, and a charge at the 23:45 dip was followed by NOM discharge through
the 0.28-0.30 night. With limited stored energy, discharging at a mediocre price
spends energy that earns more at a later peak.

**Behavior:** a discharge quarter must additionally be within min profit of the best
remaining sale price in the horizon — `price >= best_later - min_profit` for NOM
(full tariff) and `epex >= best_later_epex - min_profit` for export. On a flat
plateau every quarter is within the band, so discharge still happens across the whole
plateau; only clearly-lower quarters are skipped. Live 2027-01-02 simulation: the
afternoon discharge starts at 14:45 (0.306, inside the 0.297+ band) instead of 14:15
(0.28), and the night after the 23:45 charge no longer discharges.

### 10.36.14 No "start early, may cost a little" for NOM discharge or the 30 % top-up — **IMPLEMENTED** (v0.9.22)

**Why (user, 2027-01-02):** the near-peak band (§10.36.13) still started a NOM block
at 14:45 (0.306) with gaps, instead of at the peak; and the reserve top-up charged at
00:15 (0.296) under the +0.02 tolerance even though 04:00 (0.276) was still coming. The
early-start tolerance must not apply to NOM discharge or to the 30 % reserve top-up.

**Behavior (refined in v0.9.23):** NOM discharge requires
`price >= best_later - min_profit/2` — only the top band around the remaining peak
(with min profit 0.06 the band is 3 cent). A strict suffix-max rule (v0.9.22) was too
tight: with 33 % SOC it discharged nothing at all on 01-02 even though 17:00-20:00
sat at 0.33 while the horizon max (01-03 0.358) is only 3 cent higher. The halved band
starts the block at 17:15 (0.331) instead of 14:45 (0.306) or nothing. Export keeps
the full min-profit epex band. The soft reserve top-up uses a strict running minimum
(`price <= min_later[next]`), no +0.02 tolerance.

### 10.36.15 Estimated profit uses accrual accounting (no double counting) — **IMPLEMENTED** (v0.9.24)

**Why (user, 2027-01-02):** the plan looked right but `estimated_profit_eur` reported
-4.4 EUR. Two accounting bugs: (1) charged energy was expensed at purchase AND its
layer cost was subtracted again when discharged (double counting); (2) the energy still
stored at the end of the horizon was never credited back.

**Behavior:** profit = Σ sale revenue − Σ purchase cost + ending inventory value
(remaining cost layers) − beginning inventory value (initial stored kWh × stored
value). Live 2027-01-02 simulation: +1.55 EUR instead of -4.39 EUR for the same plan.
