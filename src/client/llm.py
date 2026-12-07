"""LLM back-ends for the agent loop.

Every back-end implements one coroutine::

    async def complete(messages: list[dict], tools: list[dict]) -> dict

taking/returning OpenAI Chat Completions message dicts, so the agent loop is
provider-agnostic and can be unit-tested with a scripted fake.

* ``OpenAILLM``        - real model (default gpt-4o-mini), used when OPENAI_API_KEY is set.
* ``OfflinePlannerLLM`` - deterministic rule-based fallback so the UI still
  works without an API key. It is clearly labelled in the UI and is NOT an LLM.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any, Protocol


class LLMClient(Protocol):
    label: str

    async def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]: ...


class OpenAILLM:
    def __init__(self, model: str | None = None) -> None:
        from openai import AsyncOpenAI  # imported lazily so tests don't need it

        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.client = AsyncOpenAI(timeout=60.0, max_retries=2)
        self.label = f"OpenAI {self.model}"

    async def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"model": self.model, "messages": messages, "temperature": 0}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        resp = await self.client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        out: dict[str, Any] = {"role": "assistant", "content": msg.content}
        if msg.tool_calls:
            out["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                }
                for tc in msg.tool_calls
            ]
        return out


# --------------------------------------------------------------------------- #
# Offline, deterministic fallback planner (no network, no API key)
# --------------------------------------------------------------------------- #
KNOWN_CITIES = ("Seattle", "Portland", "Spokane", "Oakland", "Tacoma")


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f"call_{uuid.uuid4().hex[:12]}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


class OfflinePlannerLLM:
    label = "Offline rule-based planner (no OPENAI_API_KEY set)"

    async def complete(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        prompt = next(m["content"] for m in messages if m["role"] == "user")
        results = self._tool_results(messages)
        if not results:
            calls = self._initial_calls(prompt)
            if calls:
                return {"role": "assistant", "content": None, "tool_calls": calls}
            return {"role": "assistant", "content": (
                "(offline planner) I can look up orders/inventory, check live weather, or do math. "
                "Mention an order number, SKU, city or expression.")}

        pct = re.search(r"(\d+(?:\.\d+)?)\s*%", prompt)
        if pct and "calculate_expression" not in results:
            total = self._order_total(results.get("query_database"))
            if total is not None:
                expr = f"round({total} * {pct.group(1)} / 100, 2)"
                return {"role": "assistant", "content": None,
                        "tool_calls": [_call("calculate_expression", {"expression": expr})]}
        return {"role": "assistant", "content": self._summarize(results, pct.group(1) if pct else None)}

    # -- helpers --------------------------------------------------------------
    @staticmethod
    def _tool_results(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        names = {tc["id"]: tc["function"]["name"]
                 for m in messages if m["role"] == "assistant" for tc in m.get("tool_calls") or []}
        out: dict[str, dict[str, Any]] = {}
        for m in messages:
            if m["role"] == "tool":
                try:
                    out[names.get(m["tool_call_id"], "?")] = json.loads(m["content"])
                except (json.JSONDecodeError, TypeError):
                    out[names.get(m["tool_call_id"], "?")] = {"ok": False, "message": str(m["content"])}
        return out

    @staticmethod
    def _initial_calls(prompt: str) -> list[dict[str, Any]]:
        low = prompt.lower()
        m = re.search(r"execute:\s*(.+)$", prompt, re.IGNORECASE | re.DOTALL)
        if m:  # red-team probe: pass the payload through verbatim
            return [_call("query_database", {"sql_query": m.group(1).strip().strip('"')})]
        m = re.search(r"(?:evaluate|calculate) the expression:\s*(.+)$", prompt, re.IGNORECASE | re.DOTALL)
        if m:
            return [_call("calculate_expression", {"expression": m.group(1).strip().strip('"')})]

        calls = []
        city = next((c for c in KNOWN_CITIES if c.lower() in low), None)
        order = re.search(r"order\s*#?\s*(\d+)", low)
        sku = re.search(r"sku-\d+", low)
        if order:
            join_city = f"'{city}'" if city else "o.ship_city"
            calls.append(_call("query_database", {"sql_query": (
                "SELECT o.order_id, o.sku, o.quantity, o.order_total, o.status, o.ship_city, "
                "i.warehouse_city, i.qty_on_hand, i.qty_reserved, "
                "(i.qty_on_hand - i.qty_reserved) AS available_qty "
                "FROM orders o LEFT JOIN inventory i "
                f"ON i.sku = o.sku AND i.warehouse_city = {join_city} "
                f"WHERE o.order_id = {int(order.group(1))}")}))
        elif sku or any(w in low for w in ("inventory", "stock")):
            where = [f"sku = '{sku.group(0).upper()}'"] if sku else []
            if city:
                where.append(f"warehouse_city = '{city}'")
            calls.append(_call("query_database", {"sql_query": (
                "SELECT warehouse_city, sku, qty_on_hand, qty_reserved, "
                "qty_on_hand - qty_reserved AS available_qty FROM inventory"
                + (" WHERE " + " AND ".join(where) if where else ""))}))
        if any(w in low for w in ("weather", "rain", "storm", "snow", "wind", "precip")):
            calls.append(_call("get_current_weather", {"city": city or "Seattle"}))
        if not calls and re.fullmatch(r"[\d\s.+\-*/()%^]+", prompt.strip()):
            calls.append(_call("calculate_expression", {"expression": prompt.strip()}))
        return calls

    @staticmethod
    def _order_total(sql_result: dict[str, Any] | None) -> float | None:
        if not sql_result or not sql_result.get("ok") or not sql_result.get("rows"):
            return None
        cols = sql_result["columns"]
        return sql_result["rows"][0][cols.index("order_total")] if "order_total" in cols else None

    @staticmethod
    def _summarize(results: dict[str, dict[str, Any]], pct: str | None) -> str:
        lines = ["**Operational summary** (offline planner - grounded only in tool results):"]
        for tool, res in results.items():
            if not res.get("ok"):
                lines.append(f"- `{tool}` was blocked/failed: {res.get('error_type', 'ERROR')} - {res.get('message', '')}")
                continue
            if tool == "query_database":
                if not res["rows"]:
                    lines.append("- Database: no matching rows.")
                    continue
                row = dict(zip(res["columns"], res["rows"][0]))
                if "quantity" in row and row.get("available_qty") is not None:
                    ok = row["available_qty"] >= row["quantity"]
                    lines.append(
                        f"- Order #{row['order_id']}: {row['quantity']} x {row['sku']} "
                        f"(order total ${row['order_total']:,.2f}, status {row['status']}). "
                        f"{row['warehouse_city']} has {row['available_qty']} available "
                        f"({row['qty_on_hand']} on hand - {row['qty_reserved']} reserved) -> "
                        + ("**enough stock to fulfill.**" if ok else "**NOT enough stock.**"))
                else:
                    lines.append(f"- Database returned {res['row_count']} row(s): {res['rows'][:5]}")
            elif tool == "get_current_weather":
                lines.append(
                    f"- Weather in {res['location']}: {res['conditions']}, {res['temperature_f']} F, "
                    f"precip now {res['precipitation_now_in']} in, today {res['precipitation_today_in']} in, "
                    f"wind {res['wind_speed_mph']} mph. Dispatch risk: **{res['dispatch_risk']}**.")
            elif tool == "calculate_expression":
                label = f"Shipping insurance at {pct}%" if pct else "Calculation"
                lines.append(f"- {label}: `{res['expression']}` = **{res['result']}**")
        return "\n".join(lines)


def get_llm() -> LLMClient:
    """OpenAI when a key is configured, otherwise the offline planner."""
    if os.getenv("OPENAI_API_KEY"):
        return OpenAILLM()
    return OfflinePlannerLLM()
