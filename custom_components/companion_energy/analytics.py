"""Read-only client for the Companion analytics API (GraphQL).

Unlike the Customer API's interval-data read, which returns each series from
the source Companion prefers, the analytics API lists every sensor of an asset
and reads any one of them. It takes the same API key; the key needs the
``assets:read`` and ``sensordata:read`` scopes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from .api_client import CompanionEnergyApiClient, CompanionEnergyApiError

if TYPE_CHECKING:
    import aiohttp

# ponytail: production host hardcoded, like DASHBOARD_ASSET_URL. Derive it from
# the configured base URL if anyone runs against the dev/tst Customer API.
ANALYTICS_URL = "https://analytics-api.companion.energy"

# Hourly buckets per request: the API caps a response, and a year is 8760.
WINDOW = timedelta(days=90)

_SENSORS = """
query Sensors($customer_id: UUID!, $asset_id: UUID!) {
  asset(customer_id: $customer_id, uuid: $asset_id) {
    sensors {
      uuid sensor_type direction unit granularity
      datetime_first_data_utc datetime_last_data_utc
    }
  }
}
"""

_PREFERRED = """
query Preferred($customer_id: UUID!, $asset_id: UUID!,
                $sensor_type: SensorType!, $direction: SensorDirection!) {
  asset(customer_id: $customer_id, uuid: $asset_id) {
    preferred_sensor(sensor_type: $sensor_type, direction: $direction) { uuid }
  }
}
"""

_HOURS = """
query Hours($customer_id: UUID!, $sensor_id: UUID!, $from: Time!, $to: Time!) {
  sensorSeries(customer_id: $customer_id, sensor_id: $sensor_id,
               from: $from, to: $to, granularity: HOUR) { time sum }
}
"""


class CompanionAnalyticsError(CompanionEnergyApiError):
    """The analytics API answered with GraphQL errors (e.g. a missing scope)."""


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class CompanionAnalyticsClient(CompanionEnergyApiClient):
    """GraphQL over the Customer API client's retrying transport."""

    def __init__(
        self, api_key: str, session: aiohttp.ClientSession, url: str = ANALYTICS_URL
    ) -> None:
        super().__init__(url, api_key, session)

    async def query(self, query: str, variables: dict) -> dict:
        body = await self._request(
            "POST",
            "/graphql",
            json={"query": query, "variables": variables},
            idempotent=True,  # read-only
        )
        if body.get("errors"):
            raise CompanionAnalyticsError(
                "; ".join(e.get("message", "?") for e in body["errors"])
            )
        return body.get("data") or {}

    async def asset_sensors(self, customer_id: str, asset_id: str) -> list[dict] | None:
        """The asset's sensors, or None when the analytics API has no such asset."""
        data = await self.query(
            _SENSORS, {"customer_id": customer_id, "asset_id": asset_id}
        )
        asset = data.get("asset")
        return None if asset is None else asset.get("sensors") or []

    async def preferred_sensor(
        self, customer_id: str, asset_id: str, sensor_type: str, direction: str
    ) -> str | None:
        data = await self.query(
            _PREFERRED,
            {
                "customer_id": customer_id,
                "asset_id": asset_id,
                "sensor_type": sensor_type,
                "direction": direction,
            },
        )
        return ((data.get("asset") or {}).get("preferred_sensor") or {}).get("uuid")

    async def sensor_hours(
        self, customer_id: str, sensor_id: str, start: datetime, end: datetime
    ) -> dict[float, float]:
        """The sensor's amount per UTC hour in [start, end)."""
        hours: dict[float, float] = {}
        while start < end:
            stop = min(start + WINDOW, end)
            data = await self.query(
                _HOURS,
                {
                    "customer_id": customer_id,
                    "sensor_id": sensor_id,
                    "from": _stamp(start),
                    "to": _stamp(stop),
                },
            )
            for bucket in data.get("sensorSeries") or []:
                if bucket.get("sum") is not None:
                    hour = datetime.fromisoformat(bucket["time"].replace("Z", "+00:00"))
                    hours[hour.timestamp()] = bucket["sum"]
            start = stop
        return hours
