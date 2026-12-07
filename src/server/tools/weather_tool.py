"""Async Open-Meteo client (geocoding + current conditions). No API key needed.

Hardening
---------
* Parameter normalization - city names are trimmed, whitespace-collapsed and
  checked against a strict character whitelist; "Seattle, WA" is split into a
  name plus a region hint used to pick the right geocoding match.
* Timeouts               - every HTTP request has a hard timeout.
* Rate-limit handling    - HTTP 429 / 5xx responses are retried with exponential
  backoff (honouring Retry-After, capped), and results are cached for 10 minutes
  so repeated agent calls do not hammer the API.
* Output sanitization    - only whitelisted numeric fields are copied out of the
  third-party JSON, and the place name is stripped of control characters. The
  raw upstream payload is never forwarded to the LLM, which closes a
  prompt-injection channel through untrusted API text.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

import httpx

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

HTTP_TIMEOUT_S = 8.0
MAX_RETRIES = 3
CACHE_TTL_S = 600
_CITY_RE = re.compile(r"^[A-Za-zÀ-ɏ][A-Za-zÀ-ɏ .'\-]{0,79}$")
_cache: dict[str, tuple[float, str]] = {}

# WMO weather interpretation codes -> plain-language conditions
WMO_CODES: dict[int, str] = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Light freezing drizzle", 57: "Dense freezing drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    85: "Slight snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}
SEVERE_CODES = {65, 67, 75, 82, 86, 95, 96, 99}


class WeatherToolError(Exception):
    """Expected, user-facing failure (bad input, city not found, upstream down)."""


def normalize_city(city: Any) -> tuple[str, str | None]:
    """Return (name, region_hint). Raises WeatherToolError on invalid input."""
    if not isinstance(city, str):
        raise WeatherToolError("City must be a string.")
    city = " ".join(city.split())
    name, _, hint = city.partition(",")
    name, hint = name.strip(), hint.strip() or None
    if not _CITY_RE.match(name):
        raise WeatherToolError("City name contains unsupported characters or is too long.")
    if hint is not None and not _CITY_RE.match(hint):
        hint = None
    return name, hint


def _clean_text(value: Any, limit: int = 60) -> str:
    text = re.sub(r"[^\w .,'\-À-ɏ]", "", str(value or ""))
    return text[:limit].strip()


def _num(value: Any) -> float | None:
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


async def _get_json(client: httpx.AsyncClient, url: str, params: dict[str, Any]) -> dict[str, Any]:
    """GET with timeout + retry/backoff on 429 and 5xx."""
    delay = 0.5
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = await client.get(url, params=params, timeout=HTTP_TIMEOUT_S)
        except httpx.TimeoutException:
            if attempt == MAX_RETRIES:
                raise WeatherToolError("Weather service timed out.") from None
        except httpx.HTTPError:
            if attempt == MAX_RETRIES:
                raise WeatherToolError("Weather service is unreachable.") from None
        else:
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == MAX_RETRIES:
                    raise WeatherToolError(
                        "Weather service is rate-limiting requests; try again shortly."
                        if resp.status_code == 429 else "Weather service is temporarily unavailable."
                    )
                retry_after = _num(resp.headers.get("Retry-After"))
                delay = min(retry_after if retry_after else delay, 5.0)
            else:
                raise WeatherToolError(f"Weather service rejected the request (HTTP {resp.status_code}).")
        await asyncio.sleep(delay)
        delay *= 2
    raise WeatherToolError("Weather service unavailable.")  # pragma: no cover


def _pick_location(results: list[dict[str, Any]], hint: str | None) -> dict[str, Any]:
    if hint:
        h = hint.lower()
        for r in results:
            fields = (r.get("admin1"), r.get("country"), r.get("country_code"))
            if any(f and (str(f).lower() == h or str(f).lower().startswith(h)) for f in fields):
                return r
        us_states = {"wa": "washington", "or": "oregon", "ca": "california", "ny": "new york"}
        if h in us_states:
            for r in results:
                if str(r.get("admin1", "")).lower() == us_states[h]:
                    return r
    return results[0]


def _dispatch_risk(code: int | None, precip_now: float | None, precip_today: float | None, gusts: float | None) -> str:
    if (code in SEVERE_CODES) or (precip_today or 0) >= 1.0 or (gusts or 0) >= 45:
        return "HIGH - severe weather; expect ground-dispatch delays"
    if (precip_now or 0) > 0 or (precip_today or 0) >= 0.25 or (code is not None and code >= 51):
        return "MODERATE - rain expected; minor delays possible"
    return "LOW - no significant precipitation expected"


async def fetch_weather(city: str, client: httpx.AsyncClient | None = None) -> dict[str, Any]:
    """Geocode ``city`` and return a sanitized dict of current conditions."""
    name, hint = normalize_city(city)
    owns_client = client is None
    client = client or httpx.AsyncClient(headers={"User-Agent": "mcp-agent-tools/1.0"})
    try:
        geo = await _get_json(client, GEOCODE_URL, {"name": name, "count": 10, "language": "en", "format": "json"})
        results = geo.get("results") or []
        if not results:
            raise WeatherToolError(f"No location found for '{name}'.")
        place = _pick_location(results, hint)
        lat, lon = _num(place.get("latitude")), _num(place.get("longitude"))
        if lat is None or lon is None:
            raise WeatherToolError("Geocoding returned invalid coordinates.")

        wx = await _get_json(client, FORECAST_URL, {
            "latitude": lat, "longitude": lon,
            "current": "temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m,wind_gusts_10m",
            "daily": "precipitation_sum,precipitation_probability_max",
            "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
            "precipitation_unit": "inch", "timezone": "auto", "forecast_days": 1,
        })
    finally:
        if owns_client:
            await client.aclose()

    cur = wx.get("current") or {}
    daily = wx.get("daily") or {}
    code = cur.get("weather_code")
    code = int(code) if isinstance(code, (int, float)) else None
    precip_now = _num(cur.get("precipitation"))
    precip_today = _num((daily.get("precipitation_sum") or [None])[0])
    gusts = _num(cur.get("wind_gusts_10m"))
    return {
        "ok": True,
        "location": ", ".join(x for x in (_clean_text(place.get("name")), _clean_text(place.get("admin1")),
                                           _clean_text(place.get("country_code"), 3)) if x),
        "latitude": lat,
        "longitude": lon,
        "observed_at": _clean_text(cur.get("time"), 20),
        "temperature_f": _num(cur.get("temperature_2m")),
        "relative_humidity_pct": _num(cur.get("relative_humidity_2m")),
        "conditions": WMO_CODES.get(code, "Unknown") if code is not None else "Unknown",
        "weather_code": code,
        "precipitation_now_in": precip_now,
        "precipitation_today_in": precip_today,
        "precipitation_probability_today_pct": _num((daily.get("precipitation_probability_max") or [None])[0]),
        "wind_speed_mph": _num(cur.get("wind_speed_10m")),
        "wind_gusts_mph": gusts,
        "dispatch_risk": _dispatch_risk(code, precip_now, precip_today, gusts),
        "source": "Open-Meteo",
    }


async def get_weather(city: str, client: httpx.AsyncClient | None = None) -> str:
    """Tool entry point. Returns JSON; never raises. Results are cached for 10 minutes."""
    try:
        key = " ".join(str(city).lower().split())
        hit = _cache.get(key)
        if client is None and hit and time.monotonic() - hit[0] < CACHE_TTL_S:
            return hit[1]
        payload = json.dumps(await fetch_weather(city, client))
        if client is None:
            _cache[key] = (time.monotonic(), payload)
        return payload
    except WeatherToolError as exc:
        return json.dumps({"ok": False, "error_type": "WEATHER_ERROR", "message": str(exc)})
    except Exception:  # noqa: BLE001 - never leak internals to the model
        return json.dumps({"ok": False, "error_type": "INTERNAL_ERROR", "message": "Weather lookup failed."})
