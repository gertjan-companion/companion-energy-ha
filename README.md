# Companion Energy — Home Assistant Integration

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)

A [Home Assistant](https://www.home-assistant.io/) custom integration for the [Companion.energy](https://companion.energy) Customer API. Monitor your energy assets, read active steering setpoints, and push telemetry data — all from Home Assistant.

## Features

- **Asset sensors** — power (kW), steering state, and state of charge (batteries) for every configured asset
- **Telemetry service** — push power, energy counters, or SOC readings back to Companion Energy from automations
- **Interval services** — upload energy, heat, or gas volume per interval
- **Companion data in statistics** — import each asset's interval data from the Companion platform into Home Assistant, e.g. for the Energy dashboard
- **Meter links** — upload a meter sensor (electricity counter, gas, heat) to an asset with no automations
- **Steering automations** — apply CE setpoints to your hardware (see the [Huawei Solar setup guide](docs/huawei-solar-setup.md))

## Prerequisites

- Home Assistant 2024.1 or later
- [HACS](https://hacs.xyz) installed
- A Companion Energy API key — generate one from the Companion Energy dashboard under **Customer → API Keys**. New keys look like `sk_live_...`; older ones (`sk-comp-...`) still work.

## Installation

### Via HACS (recommended)

1. Open HACS → **Integrations** → ⋮ menu → **Custom repositories**
2. Add `https://github.com/gertjan-companion/companion-energy-ha` as an **Integration**
3. Search for **Companion Energy** and install
4. Restart Home Assistant

### Manual

Copy `custom_components/companion_energy/` into your HA `config/custom_components/` directory and restart.

The Companion Energy icon and logo ship in `custom_components/companion_energy/brand/`; Home Assistant serves them from there on 2026.3 or later. Older installs fall back to a generic placeholder — the integration works either way.

## Configuration

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **Companion Energy**
3. Enter your API base URL (`https://api.companion.energy/v2`) and API key
4. Select which customers to monitor

## Meter links

Under **Configure** on the integration, link a meter sensor to an asset and Home Assistant uploads it by itself. The sensor must total up (state class `total` or `total_increasing`).

| Kind | Sensor unit | Sent as |
|---|---|---|
| Electricity import / export | energy (Wh, kWh, …) | cumulative counter to `/telemetry`, once per interval when it changed |
| Gas | volume (m³, ft³, …) | m³ per interval to `/interval-data` (`gas_volume`) |
| Heat | energy | thermal kWh per interval to `/interval-data` (`heat_energy`) |

Each link adds an upload sensor to the asset's device, e.g. `sensor.home_gas_upload`: a timestamp of the last upload the API accepted, with `source`, `last_error` and `last_error_at` attributes. Use it to alert when uploads stop.

If the API refuses the key (revoked, replaced), Home Assistant asks for a new one under **Settings → Devices & Services**. Entering it resumes the uploads where they stopped.

Gas and heat need an API integration on the asset with a granularity of 5, 15 or 30 minutes or 1 hour. They are computed from the recorder's 5-minute statistics, so missed intervals are sent after a restart. See the [P1 meter guide](docs/p1-meter-setup.md).

## Companion data in statistics

Under **Configure → Import Companion data into statistics**, choose per asset what to import from the Companion platform into Home Assistant's long-term statistics, e.g. to use in the **Energy dashboard** or next to a local meter.

- **Per sensor**, where the analytics API knows the asset: every energy, gas or heat sensor of the asset is listed on its own with its interval, the period it has data for, and which one Companion prefers, e.g. "Home: energy in · 5 min · 2025-08-26 → 2026-12-01 · sensor 18cf9308". So you can pick one source over another. The API key needs `assets:read` and `sensordata:read`.
- **Per series** otherwise (or when the key lacks those scopes): the asset's series from the Customer API, each from the source Companion prefers.

Each choice becomes one statistic with id `companion_energy:<asset>_<type>_<direction>[_<sensor>]`.

- Every 3 hours the last 7 days are re-imported, so data that reaches Companion late, or is corrected, is picked up.
- For older history, run the `companion_energy.import_companion_data` action with a `start` (and optionally an `asset_id`). It imports up to now and returns how many hours it wrote.
- Data is imported per hour: Home Assistant's long-term statistics, and the Energy dashboard, are hourly, and external data cannot be imported at a finer grain.

## Entities

### Asset sensors (one device per asset)

| Entity | Unit | Notes |
|---|---|---|
| `sensor.<asset>_power` | kW | Positive = charge/consume; negative = discharge/produce |
| `sensor.<asset>_steering_state` | — | One of: `charge`, `discharge`, `self consumption`, `curtailment`, `max`, `off`, `consumption`, `injection`, `unsteered`. Note the space in `self consumption` — that is the API's wire value, not an underscore. |
| `sensor.<asset>_state_of_charge` | % | Batteries only; reflects the last submitted SOC |

## Services

### `companion_energy.submit_telemetry`

Submit real-time telemetry for an asset.

| Field | Type | Required | Description |
|---|---|---|---|
| `customer_id` | string | ✓ | Customer UUID |
| `asset_id` | string | ✓ | Asset UUID |
| `timestamp_utc` | string | | ISO 8601 UTC timestamp (server default: now) |
| `soc` | float (0–1) | | Battery state of charge |
| `power_kw` | float | | Instantaneous power (mutually exclusive with energy fields) |
| `consumption_kwh` | float | | Cumulative consumption counter (mutually exclusive with `power_kw`) |
| `injection_kwh` | float | | Cumulative injection counter (mutually exclusive with `power_kw`) |
| `inlet_temperature_celsius` | float | | Measured inlet temperature in °C (thermal storage only) |
| `outlet_temperature_celsius` | float | | Measured outlet or tank probe temperature in °C (thermal storage only) |

Example automation:

```yaml
action:
  - service: companion_energy.submit_telemetry
    data:
      customer_id: "789e4567-e89b-12d3-a456-426614174000"
      asset_id: "456e4567-e89b-12d3-a456-426614174000"
      soc: "{{ states('sensor.my_battery_soc') | float / 100 }}"
```

#### Thermal storage temperature

**Requires server support.** The published Companion Customer API does not currently list either temperature field. Do not enable a temperature automation unless your Customer API supports those fields.

- An API without temperature support can return HTTP 422 for a temperature-only request. Adding power or energy is not a workaround: the API can accept those values and ignore temperature.
- The action reports an error unless the API confirms each submitted temperature. Other readings in the same request may still succeed.
- This action does not create Home Assistant sensors or upload heat into or out of the tank or its calculated thermal state of charge.

If your API supports temperature upload, select the tank's customer in Home Assistant. Use `outlet_temperature_celsius` for a single tank probe. Companion uses the outlet reading to calculate stored heat. Send readings in °C. Skip the action if the probe is unavailable.

```yaml
action: companion_energy.submit_telemetry
data:
  customer_id: "YOUR_CUSTOMER_UUID"
  asset_id: "YOUR_THERMAL_STORAGE_ASSET_UUID"
  outlet_temperature_celsius: "{{ states('sensor.hot_water_temperature') | float }}"
```

### `companion_energy.submit_gas_intervals`

Upload gas consumed per interval for a gas connection asset.

| Field | Type | Required | Description |
|---|---|---|---|
| `customer_id` | string | ✓ | Customer UUID |
| `asset_id` | string | ✓ | Gas connection asset UUID |
| `points` | list | ✓ | `{timestamp_utc, value}` per interval: UTC interval start and m³ used in it (≥ 0) |

Companion converts m³ to kWh with the connection's calorific value. See the [P1 meter guide](docs/p1-meter-setup.md) for a complete automation.

### `companion_energy.backfill_statistics`

Upload a meter's history (gas or heat) from Home Assistant's statistics to an asset, per interval of its API integration. Fields: `customer_id`, `asset_id`, `entity_id`, `kind` (`gas` or `heat`), `start`, optional `end` (default now). Returns `{points, first, last}`. Safe to run again. See the [P1 meter guide](docs/p1-meter-setup.md#history).

## Hardware integration guides

- [P1 meter (electricity and gas)](docs/p1-meter-setup.md) — upload grid import and 5-minute gas use from a smart meter
- [Huawei Solar (EMMA + LUNA2000 + SUN2000)](docs/huawei-solar-setup.md) — telemetry push and steering automations
- [Electric boilers](docs/e-boiler-setup.md) — report electricity use and measured heat output, and read steering targets

## Development

```bash
uv sync
uv run pre-commit install
uv run ruff check .
uv run ruff format .
uv run pytest
```

## License

MIT
