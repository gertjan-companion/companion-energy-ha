# P1 meter setup (electricity and gas)

Report a home's electricity and gas use from a P1 (DSMR) meter, for example through the HomeWizard P1 integration.

In Companion Energy, add an **API** integration to:

- the **grid connection** asset, for electricity;
- the **gas connection** asset, for gas, with **5-minute** granularity. Set the connection's calorific value (kWh/m³, from your gas bill) so Companion can convert m³ to kWh.

Select the customer in Home Assistant.

## Link the meters (no automations)

Go to **Settings → Devices & Services → Companion Energy → Configure → Link a meter to an asset**, once per meter:

| Asset | What the meter measures | Meter sensor (example) |
|---|---|---|
| Grid connection | Electricity import | `sensor.p1_meter_energy_import` |
| Grid connection | Electricity export | `sensor.p1_meter_energy_export` |
| Gas connection | Gas | `sensor.gas_meter_gas` |

Home Assistant then uploads by itself:

- **Electricity:** the cumulative counter in kWh, once per interval of the asset's API integration (5 minutes if it has none), when it changed.
- **Gas:** the m³ used in each interval of the gas connection's API integration (5, 15 or 30 minutes or 1 hour), computed from Home Assistant's 5-minute statistics. After a restart or an outage it sends the intervals it missed, as far back as those statistics go (about 10 days by default).

The sensor's unit is converted (Wh → kWh, ft³ → m³). A negative amount after a meter correction is sent as 0. An interval during which Home Assistant was down is skipped rather than lumped into the next one.

A new link starts at the current interval. To upload older history, see [History](#history).

The automations below do the same by hand. Use them if you need something the links do not do.

## Electricity

Send the cumulative import counter (kWh) whenever it changes. Companion derives the intervals from it. Readings must arrive in order: a timestamp older than the last one sent is rejected.

```yaml
automation:
  - alias: Companion - upload P1 electricity import
    triggers:
      - trigger: state
        entity_id: sensor.p1_meter_energy_import
    conditions:
      - condition: template
        value_template: "{{ trigger.to_state.state | is_number }}"
    actions:
      - action: companion_energy.submit_telemetry
        data:
          customer_id: "YOUR_CUSTOMER_UUID"
          asset_id: "YOUR_GRID_CONNECTION_ASSET_UUID"
          timestamp_utc: "{{ trigger.to_state.last_updated.strftime('%Y-%m-%dT%H:%M:%S') }}"
          consumption_kwh: "{{ trigger.to_state.state | float }}"
    mode: queued
```

If you also export, add `injection_kwh` from the export counter in the same call.

## Gas

The P1 gas reading is a cumulative counter in m³. The gas API takes the volume used **per interval**, so a `utility_meter` turns the counter into 5-minute amounts. Its `last_period` attribute holds the 5 minutes that just ended.

```yaml
utility_meter:
  gas_5min_m3:
    name: Gas 5-minute m³   # entity id: sensor.gas_5_minute_m3
    source: sensor.gas_meter_gas
    cron: "*/5 * * * *"

automation:
  - alias: Companion - upload last 5 minutes of gas
    triggers:
      - trigger: time_pattern
        minutes: /5
        seconds: 20   # after the utility meter has rolled over
    conditions:
      - condition: template
        value_template: "{{ state_attr('sensor.gas_5_minute_m3', 'last_period') | is_number }}"
    actions:
      - action: companion_energy.submit_gas_intervals
        data:
          customer_id: "YOUR_CUSTOMER_UUID"
          asset_id: "YOUR_GAS_CONNECTION_ASSET_UUID"
          points:
            - timestamp_utc: >
                {% set t = utcnow() %}
                {{ (t.replace(minute=t.minute - t.minute % 5, second=0, microsecond=0)
                    - timedelta(minutes=5)).strftime('%Y-%m-%dT%H:%M:%SZ') }}
              value: "{{ [state_attr('sensor.gas_5_minute_m3', 'last_period') | float, 0] | max | round(3) }}"
    mode: single
```

Notes:

- `utility_meter` derives the entity id from `name`, not from the key: `gas_5min_m3` with the name above becomes `sensor.gas_5_minute_m3`.
- The timestamp is the **start** of the interval in UTC.
- Values cannot be negative. A meter correction can make `last_period` negative, so the template sends 0 instead.
- The unit is fixed by the first upload to the connection. Send m³ from the start.
- Sending a timestamp again overwrites it, so a missed interval can be re-sent later.

### History

Upload older gas use with the `companion_energy.backfill_statistics` action, for example from **Developer tools → Actions**:

```yaml
action: companion_energy.backfill_statistics
data:
  customer_id: "YOUR_CUSTOMER_UUID"
  asset_id: "YOUR_GAS_CONNECTION_ASSET_UUID"
  entity_id: sensor.gas_meter_gas
  kind: gas
  start: "2026-01-01 00:00:00"
```

It reads Home Assistant's statistics for the sensor: the real 5-minute amounts for the last ~10 days, and before that each hour's amount spread evenly over its intervals. Hours during which Home Assistant was down are left out. The response reports how many points it sent and the first and last. Running it again, or over a period a meter link already sent, overwrites the same intervals with the same values.
