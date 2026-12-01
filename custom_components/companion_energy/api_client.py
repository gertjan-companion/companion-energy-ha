"""Async HTTP client for the Companion Energy Customer API."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import aiohttp

from .const import (
    API_PATH_ASSET_SETPOINT,
    API_PATH_ASSETS,
    API_PATH_CUSTOMERS,
    API_PATH_ENERGY_INTERVALS,
    API_PATH_INTERVAL_DATA,
    API_PATH_TELEMETRY,
    SETPOINT_SCHEDULE_LIMIT,
)

# Statuses the API asks to retry: 503 means a write could not be confirmed,
# 429 that the client is going too fast. Both may carry Retry-After.
RETRY_STATUSES = (429, 503)
RETRY_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2.0
RETRY_AFTER_MAX_SECONDS = 60.0
# Points per interval-data request. The API sets no limit of its own; this
# keeps a catch-up or backfill of weeks of 5-minute points to sane requests.
MAX_POINTS_PER_REQUEST = 1000

if TYPE_CHECKING:
    from datetime import datetime

_LOGGER = logging.getLogger(__name__)


class CompanionEnergyApiError(Exception):
    """General API error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class CompanionEnergyAuthError(CompanionEnergyApiError):
    """Authentication / authorisation failure (HTTP 401 or 403)."""


class CompanionEnergyApiClient:
    """Thin async wrapper around aiohttp for the Companion Energy Customer API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        session: aiohttp.ClientSession,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._session = session
        self._sleep = asyncio.sleep

    # ------------------------------------------------------------------
    # Public methods
    # ------------------------------------------------------------------

    async def get_customers(self) -> list[dict]:
        """Return list of accessible customers: [{id, name}, ...]."""
        data = await self._request("GET", API_PATH_CUSTOMERS)
        return data.get("customers", [])

    async def get_assets(self, customer_id: str) -> list[dict]:
        """Return all assets for *customer_id* with full detail fields."""
        path = API_PATH_ASSETS.format(customer_id=customer_id)
        params = {
            "fields": (
                "location,asset_type,customer_id,customer_name,"
                "config,nomination_enabled,steering_enabled,integrations"
            )
        }
        data = await self._request("GET", path, params=params)
        return data.get("assets", [])

    async def get_asset_setpoint(self, customer_id: str, asset_id: str) -> dict | None:
        """Return the current setpoint for an asset, or None if unavailable.

        Asks for the schedule ahead as well: the API leaves `scheduled_setpoints`
        out entirely unless `limit` is passed.
        """
        path = API_PATH_ASSET_SETPOINT.format(
            customer_id=customer_id, asset_id=asset_id
        )
        try:
            return await self._request(
                "GET", path, params={"limit": SETPOINT_SCHEDULE_LIMIT}
            )
        except CompanionEnergyApiError as exc:
            # 404 means no setpoint while steering is inactive — not an error
            if exc.status == 404:
                return None
            raise

    async def submit_telemetry(
        self, customer_id: str, asset_id: str, payload: dict
    ) -> dict:
        """POST telemetry data and return the response body."""
        path = API_PATH_TELEMETRY.format(customer_id=customer_id, asset_id=asset_id)
        return await self._request("POST", path, json=payload)

    async def submit_energy_intervals(
        self,
        customer_id: str,
        asset_id: str,
        *,
        consumption: list[dict] | None = None,
        injection: list[dict] | None = None,
    ) -> dict:
        """POST interval energy data for an asset and return the response body.

        Each entry in *consumption* / *injection* must be a dict with keys:
          - ``timestamp_utc`` (str): ISO 8601 UTC, e.g. ``"2025-01-15T10:00:00Z"``
          - ``energy_kwh`` (float): Non-negative kWh for that interval period.
        """
        path = API_PATH_ENERGY_INTERVALS.format(
            customer_id=customer_id, asset_id=asset_id
        )
        payload: dict = {}
        if consumption is not None:
            payload["consumption"] = consumption
        if injection is not None:
            payload["injection"] = injection
        return await self._request("POST", path, json=payload)

    async def submit_heat_intervals(
        self, customer_id: str, asset_id: str, points: list[dict]
    ) -> dict:
        """Upload heat produced, as thermal kWh per interval."""
        return await self.submit_interval_series(
            customer_id, asset_id, "heat_energy", "injection", points
        )

    async def submit_gas_intervals(
        self, customer_id: str, asset_id: str, points: list[dict]
    ) -> dict:
        """Upload gas consumed, in the connection's volume unit per interval."""
        return await self.submit_interval_series(
            customer_id, asset_id, "gas_volume", "consumption", points
        )

    async def submit_interval_series(
        self,
        customer_id: str,
        asset_id: str,
        series_type: str,
        direction: str,
        points: list[dict],
    ) -> dict:
        """POST one series, in requests of at most MAX_POINTS_PER_REQUEST points.

        Chunks go in order, so a later chunk never lands before an earlier one.
        Re-sending a timestamp overwrites it, which makes the upload safe to
        retry. Returns the last response, with ``points_stored`` summed.
        """
        path = API_PATH_INTERVAL_DATA.format(customer_id=customer_id, asset_id=asset_id)
        result: dict = {}
        stored = 0
        for start in range(0, len(points), MAX_POINTS_PER_REQUEST):
            chunk = points[start : start + MAX_POINTS_PER_REQUEST]
            result = await self._request(
                "POST",
                path,
                json={
                    "series": [
                        {"type": series_type, "direction": direction, "points": chunk}
                    ]
                },
                idempotent=True,
            )
            for series in result.get("series") or []:
                stored += series.get("points_stored") or 0
        if result.get("series"):
            result = {**result, "points_stored": stored}
        return result

    async def get_interval_data(
        self,
        customer_id: str,
        asset_id: str,
        *,
        start: datetime,
        end: datetime,
        types: list[str],
    ) -> dict:
        """Read the asset's interval series of *types* in [start, end)."""
        path = API_PATH_INTERVAL_DATA.format(customer_id=customer_id, asset_id=asset_id)
        params = [
            ("start", start.strftime("%Y-%m-%dT%H:%M:%SZ")),
            ("end", end.strftime("%Y-%m-%dT%H:%M:%SZ")),
            *(("type", series_type) for series_type in types),
        ]
        return await self._request("GET", path, params=params)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _request(
        self, method: str, path: str, *, idempotent: bool = False, **kwargs
    ) -> dict:
        """Send a request, retrying what the API or the network says to retry.

        429 and 503 are retried for every request: the API either did not take
        the write or asks to slow down. A timeout or dropped connection is only
        retried for reads and for writes that are safe to repeat
        (*idempotent*): a telemetry reading that did arrive would be refused
        the second time, as not after the last stored value.
        """
        url = self._base_url + path
        headers = {"Authorization": f"Bearer {self._api_key}"}
        retry_network = idempotent or method == "GET"
        for attempt in range(1, RETRY_ATTEMPTS + 1):
            last = attempt == RETRY_ATTEMPTS
            try:
                async with self._session.request(
                    method, url, headers=headers, **kwargs
                ) as resp:
                    if resp.status in (401, 403):
                        _LOGGER.error(
                            "Auth error HTTP %s on %s %s", resp.status, method, url
                        )
                        raise CompanionEnergyAuthError(
                            f"Authentication failed: HTTP {resp.status} on {method} {url}",
                            status=resp.status,
                        )
                    if resp.status in RETRY_STATUSES and not last:
                        delay = _retry_delay(resp.headers.get("Retry-After"), attempt)
                        _LOGGER.debug(
                            "HTTP %s on %s %s, retrying in %.1fs",
                            resp.status,
                            method,
                            url,
                            delay,
                        )
                        await self._sleep(delay)
                        continue
                    if resp.status >= 400:
                        raise CompanionEnergyApiError(
                            f"HTTP {resp.status} for {method} {url}",
                            status=resp.status,
                        )
                    return await resp.json()
            except CompanionEnergyApiError:
                raise
            except (aiohttp.ClientError, TimeoutError) as exc:
                if not retry_network or last:
                    raise CompanionEnergyApiError(f"Connection error: {exc}") from exc
                await self._sleep(_retry_delay(None, attempt))
        raise AssertionError("unreachable")  # pragma: no cover


def _retry_delay(retry_after: str | None, attempt: int) -> float:
    """Seconds to wait: the server's Retry-After if it gave one, else backoff."""
    if retry_after is not None:
        try:
            return min(max(float(retry_after), 0.0), RETRY_AFTER_MAX_SECONDS)
        except ValueError:
            pass  # an HTTP date: rare, fall back to backoff
    return RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1)
