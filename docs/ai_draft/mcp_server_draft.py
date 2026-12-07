# =============================================================================
# SNAPSHOT OF THE INITIAL AI-GENERATED DRAFT  (kept for the audit trail only)
# This file is NOT imported anywhere. It intentionally contains the flaws that
# are documented in ai_prompt_log.md. Do not run it in production.
# =============================================================================
import math
import sqlite3

import httpx
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("enterprise-ops")
DB_PATH = "data/enterprise_ops.db"

BLOCKED = ["drop", "delete"]


@mcp.tool()
def query_database(sql_query: str) -> str:
    """Run a SQL query against the enterprise database."""
    for word in BLOCKED:
        if word in sql_query.lower():
            return "Error: destructive queries are not allowed"
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(sql_query)
    rows = cur.fetchall()
    conn.commit()
    conn.close()
    return str(rows)


@mcp.tool()
async def get_current_weather(city: str) -> str:
    """Get the current weather for a city."""
    async with httpx.AsyncClient() as client:
        geo = await client.get(
            "https://geocoding-api.open-meteo.com/v1/search", params={"name": city}
        )
        place = geo.json()["results"][0]
        wx = await client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current_weather": True,
            },
        )
        return str({"place": place, "weather": wx.json()})


@mcp.tool()
def calculate_expression(expression: str) -> str:
    """Evaluate a math expression."""
    safe_names = {k: getattr(math, k) for k in dir(math) if not k.startswith("_")}
    result = eval(expression, {"__builtins__": {}}, safe_names)
    return str(result)


if __name__ == "__main__":
    mcp.run()
