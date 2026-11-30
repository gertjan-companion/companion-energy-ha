# Electric boiler setup

In Companion Energy, configure an **E-boiler** asset with an **API** integration. Select its customer in Home Assistant. If you added the asset after initial setup, reload the Companion Energy integration to create its entities.

## Report electricity use and heat output

Use `companion_energy.submit_telemetry` for measured electrical input in `power_kw` or a cumulative electricity counter in `consumption_kwh`. Send one or the other, not both in the same call. If your meter reports electricity per interval instead of a cumulative counter, use `companion_energy.submit_energy_intervals` with `consumption`.

Use `companion_energy.submit_heat_intervals` for measured heat output. Each point contains the heat produced **during** one completed interval, in thermal kWh. Do not send a cumulative heat meter total or electrical consumption. Use the interval **start** in UTC and match the granularity configured in Companion Energy.

Example action: a meter measured 1.7 kWh of heat between 10:00 and 10:15 UTC.

```yaml
action: companion_energy.submit_heat_intervals
data:
  customer_id: "YOUR_CUSTOMER_UUID"
  asset_id: "YOUR_E_BOILER_ASSET_UUID"
  points:
    - timestamp_utc: "2026-11-30T10:00:00Z"
      value: 1.7
```

## Read steering targets

The **Power** sensor shows the electrical input **target** in kW, not measured power. Check it together with **Steering State**:

| State | Meaning |
|---|---|
| `consumption` | The boiler should consume at the power target. |
| `max` | The boiler should run at maximum electrical input. |
| `off` | The boiler should be idle. |
| `unsteered` | No active target is available. Leave control to the local controller. |

The integration does not send commands to the boiler. If you add a hardware-specific automation, keep the boiler's local safety controls active. Do not treat an unknown or unavailable setpoint as a command.
