# P1 meter setup (electricity and gas)

Report a home's electricity and gas use from a P1 (DSMR) meter, for example through the HomeWizard P1 integration.

In Companion Energy, add an **API** integration to:

- the **grid connection** asset, for electricity;
- the **gas connection** asset, for gas, with **5-minute** granularity. Set the connection's calorific value (kWh/m³, from your gas bill) so Companion can convert m³ to kWh.

Select the customer in Home Assistant.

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

Home Assistant keeps 5-minute statistics for about 10 days and hourly statistics after that. To upload older history, read the long-term statistics of the gas meter sensor and send the differences between consecutive sums as points, in batches of up to 1000. Spread an hourly amount over twelve 5-minute points if the integration's granularity is 5 minutes.
