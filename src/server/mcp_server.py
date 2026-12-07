"""FastMCP server exposing three sandboxed tools over stdio.

Run standalone:            uv run python -m src.server.mcp_server
Inspect with MCP Inspector: uv run mcp dev src/server/mcp_server.py

IMPORTANT: with the stdio transport, stdout *is* the JSON-RPC channel, so this
process must never print(). All logging goes to stderr.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:  # allows `mcp dev src/server/mcp_server.py` as a file path
    sys.path.insert(0, str(ROOT))

try:  # official MCP Python SDK 1.x
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:  # SDK 2.x renamed FastMCP -> MCPServer (same decorator API)
    from mcp.server.mcpserver import MCPServer as FastMCP

from data.seed_db import ensure_db
from src.server.tools import math_tool, sql_tool, weather_tool

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="[mcp-server] %(message)s")
log = logging.getLogger("mcp-server")

ensure_db(sql_tool.DEFAULT_DB_PATH)

mcp = FastMCP(
    "enterprise-ops-tools",
    instructions=(
        "Tools for an enterprise logistics operations assistant: a read-only SQL "
        "runner over the company SQLite database, live weather via Open-Meteo, and "
        "a safe calculator. Always use the calculator for arithmetic."
    ),
)


@mcp.tool()
async def query_database(sql_query: str) -> str:
    """Run ONE read-only SQLite SELECT query against the enterprise operations database.

    Use this for any question about customers, products, inventory or orders.
    Only a single SELECT (or WITH ... SELECT) statement is accepted; comments,
    stacked statements and any write/DDL keyword are rejected.

    Schema:
      customers(customer_id INTEGER, name TEXT, city TEXT, tier TEXT)
      products(sku TEXT, name TEXT, category TEXT, unit_price REAL, weight_kg REAL)
      inventory(warehouse_city TEXT, sku TEXT, qty_on_hand INTEGER,
                qty_reserved INTEGER, last_restocked TEXT)
                -- available stock = qty_on_hand - qty_reserved
      orders(order_id INTEGER, customer_id INTEGER, sku TEXT, quantity INTEGER,
             unit_price REAL, order_total REAL, ship_city TEXT, status TEXT,
             order_date TEXT)

    Args:
        sql_query: A single SQLite SELECT statement, e.g.
            "SELECT * FROM orders WHERE order_id = 4492".

    Returns:
        JSON with columns, rows and row_count, or {"ok": false, "error_type", "message"}.
    """
    log.info("query_database called")
    return await sql_tool.run_query(sql_query)


@mcp.tool()
async def get_current_weather(city: str) -> str:
    """Get live current weather and today's precipitation outlook for a city (Open-Meteo).

    Use this to check whether rain, snow, wind or storms could delay ground dispatch.

    Args:
        city: City name, optionally with a region, e.g. "Seattle" or "Seattle, WA".

    Returns:
        JSON with temperature_f, conditions, precipitation_now_in,
        precipitation_today_in, wind_speed_mph and a dispatch_risk rating,
        or {"ok": false, "error_type", "message"}.
    """
    log.info("get_current_weather called")
    return await weather_tool.get_weather(city)


@mcp.tool()
def calculate_expression(expression: str) -> str:
    """Evaluate an arithmetic expression exactly and deterministically.

    ALWAYS use this instead of doing math yourself (percentages, totals, ratios).
    Supports + - * / // % ** and parentheses, the constants pi, e, tau and the
    functions abs, round, min, max, sqrt, exp, log, log10, log2, sin, cos, tan,
    floor, ceil, factorial, hypot. Note: % is modulo; write 3.5% as 0.035.

    Args:
        expression: e.g. "9999.60 * 0.035" or "round(9999.60 * 3.5 / 100, 2)".

    Returns:
        JSON {"ok": true, "result": <number>} or {"ok": false, "error_type", "message"}.
    """
    log.info("calculate_expression called")
    return math_tool.calculate(expression)


@mcp.resource("schema://enterprise_ops")
def database_schema() -> str:
    """Live table/column listing of the enterprise operations database."""
    return sql_tool.describe_schema()


def main() -> None:
    log.info("starting enterprise-ops-tools MCP server on stdio")
    mcp.run()  # default transport = stdio


if __name__ == "__main__":
    main()
