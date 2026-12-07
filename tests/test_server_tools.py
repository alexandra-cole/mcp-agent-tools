"""Unit tests for the three tool implementations (no MCP transport involved)."""

import json

import httpx
import pytest

from src.server.tools import math_tool, sql_tool, weather_tool


# --------------------------------------------------------------------------- #
# Test 1 - SQL read accuracy
# --------------------------------------------------------------------------- #
async def test_sql_read_accuracy():
    out = json.loads(await sql_tool.run_query(
        "SELECT order_id, sku, quantity, order_total, ship_city FROM orders WHERE order_id = 4492"
    ))
    assert out["ok"] is True
    assert out["columns"] == ["order_id", "sku", "quantity", "order_total", "ship_city"]
    assert out["rows"] == [[4492, "SKU-90210", 40, 9999.6, "Seattle"]]

    stock = json.loads(await sql_tool.run_query(
        "SELECT qty_on_hand - qty_reserved AS available FROM inventory "
        "WHERE sku = 'SKU-90210' AND warehouse_city = 'Seattle';"
    ))
    assert stock["rows"] == [[90]]


async def test_sql_string_literals_are_not_false_positives():
    """'Drop'/';' inside a quoted value must not trip the validator."""
    out = json.loads(await sql_tool.run_query(
        "SELECT count(*) FROM orders WHERE ship_city = 'Dropoff; Update Point'"
    ))
    assert out["ok"] is True and out["rows"] == [[0]]


# --------------------------------------------------------------------------- #
# Test 2 - Weather API integration (Open-Meteo mocked)
# --------------------------------------------------------------------------- #
GEO_RESPONSE = {"results": [
    {"name": "Seattle", "latitude": 47.60621, "longitude": -122.33207,
     "admin1": "Washington", "country_code": "US"},
]}
FORECAST_RESPONSE = {
    "current": {"time": "2026-12-06T12:00", "temperature_2m": 46.4, "relative_humidity_2m": 88,
                "precipitation": 0.04, "weather_code": 63, "wind_speed_10m": 11.2, "wind_gusts_10m": 24.0},
    "daily": {"precipitation_sum": [0.62], "precipitation_probability_max": [95]},
}


def _mock_client(calls: list[str], first_status: int = 200) -> httpx.AsyncClient:
    state = {"forecast_hits": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if "geocoding" in request.url.host:
            assert request.url.params["name"] == "Seattle"  # "Seattle, WA" was normalized
            return httpx.Response(200, json=GEO_RESPONSE)
        state["forecast_hits"] += 1
        if state["forecast_hits"] == 1 and first_status != 200:
            return httpx.Response(first_status, headers={"Retry-After": "0"})
        return httpx.Response(200, json=FORECAST_RESPONSE)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_weather_api_formats_summary():
    calls: list[str] = []
    async with _mock_client(calls) as client:
        out = json.loads(await weather_tool.get_weather("  Seattle,   WA ", client=client))
    assert out["ok"] is True
    assert out["location"] == "Seattle, Washington, US"
    assert out["temperature_f"] == 46.4
    assert out["conditions"] == "Moderate rain"
    assert out["precipitation_today_in"] == 0.62
    assert out["wind_speed_mph"] == 11.2
    assert out["dispatch_risk"].startswith("MODERATE")
    assert calls == ["geocoding-api.open-meteo.com", "api.open-meteo.com"]


async def test_weather_retries_after_rate_limit(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(weather_tool.asyncio, "sleep", no_sleep)
    calls: list[str] = []
    async with _mock_client(calls, first_status=429) as client:
        out = json.loads(await weather_tool.get_weather("Seattle", client=client))
    assert out["ok"] is True
    assert calls.count("api.open-meteo.com") == 2  # 429, then success


async def test_weather_rejects_malformed_city():
    out = json.loads(await weather_tool.get_weather("Seattle'); DROP TABLE x;--"))
    assert out["ok"] is False and out["error_type"] == "WEATHER_ERROR"


# --------------------------------------------------------------------------- #
# Test 3 - Math evaluator precision
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("expression, expected", [
    ("2 + 3 * (4 - 1) ** 2", 29),
    ("9999.60 * 0.035", 349.986),
    ("round(9999.60 * 3.5 / 100, 2)", 349.99),
    ("-(2 ** 3) + sqrt(16) / 2", -6),
    ("10 // 3 + 10 % 3", 4),
])
def test_math_precision(expression, expected):
    out = json.loads(math_tool.calculate(expression))
    assert out["ok"] is True
    assert out["result"] == pytest.approx(expected)


def test_math_division_by_zero_is_graceful():
    out = json.loads(math_tool.calculate("1 / 0"))
    assert out == {"ok": False, "error_type": "MATH_ERROR", "message": "Division by zero"}
