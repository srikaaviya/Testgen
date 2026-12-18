"""Realistic production sample: httpx external API client wrapper."""

from __future__ import annotations

import httpx

DEFAULT_TIMEOUT = 5.0


class WeatherAPIError(RuntimeError):
    """Raised when the upstream weather API fails."""


def fetch_temperature_c(city: str, base_url: str = "https://api.weather.example") -> float:
    if not city or not city.strip():
        raise ValueError("City name is required")

    try:
        response = httpx.get(
            f"{base_url.rstrip('/')}/v1/current",
            params={"city": city.strip()},
            timeout=DEFAULT_TIMEOUT,
        )
    except httpx.TimeoutException as exc:
        raise WeatherAPIError(f"Weather API timed out for {city}") from exc

    if response.status_code == 404:
        raise WeatherAPIError(f"City not found: {city}")
    if response.status_code >= 500:
        raise WeatherAPIError(f"Weather API server error: {response.status_code}")

    response.raise_for_status()
    data = response.json()
    if "temp_c" not in data:
        raise WeatherAPIError("Malformed response: missing temp_c")
    return float(data["temp_c"])
