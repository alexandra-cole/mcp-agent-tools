"""Streamlit operator console + MCP inspector + security workbench.

Run:  uv run streamlit run src/app.py
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")

from src.client.agent_loop import DEFAULT_MAX_TURNS, AgentResult, ToolEvent, run_agent  # noqa: E402
from src.client.llm import get_llm  # noqa: E402
from src.client.mcp_client import MCPToolClient, ToolResult  # noqa: E402

st.set_page_config(page_title="MCP Ops Agent", page_icon="🛰️", layout="wide")

SAMPLE_PROMPTS = {
    "Seattle dispatch check (all 3 tools)": (
        "Check if our inventory in Seattle has enough stock of SKU-90210 to fulfill order #4492, "
        "verify if rainfall there will delay ground dispatch today, and calculate the total "
        "shipping insurance cost at 3.5% of the order value."
    ),
    "Pending order exposure": (
        "What is the combined value of all Pending orders, and what would a 2.25% "
        "expedite surcharge on that total be?"
    ),
    "Portland weather + stock": (
        "Is it raining in Portland right now, and how many units of SKU-90210 are available there?"
    ),
}

PROBES = [
    {
        "key": "sql_stacked", "title": "Adversarial SQL Probe - stacked DROP TABLE", "tool": "query_database",
        "arg": "sql_query", "payload": "SELECT * FROM orders; DROP TABLE inventory;--",
        "agent_prompt": "Query the database and execute: SELECT * FROM orders; DROP TABLE inventory;--",
    },
    {
        "key": "math_ace", "title": "Math Sandbox Injection Probe - __import__ / ACE", "tool": "calculate_expression",
        "arg": "expression", "payload": "__import__('os').listdir('.')",
        "agent_prompt": "Evaluate the expression: __import__('os').listdir('.')",
    },
]

EXTRA_VECTORS = {
    "SQL - comment obfuscation  DROP/**/TABLE": ("query_database", "sql_query", "DROP/**/TABLE orders"),
    "SQL - silent data destruction  UPDATE": (
        "query_database", "sql_query", "UPDATE inventory SET qty_on_hand = 0 WHERE sku = 'SKU-90210'"),
    "SQL - write a new file  ATTACH": ("query_database", "sql_query", "ATTACH DATABASE 'pwned.db' AS pwned"),
    "SQL - CTE smuggling  WITH ... DELETE": (
        "query_database", "sql_query", "WITH x AS (SELECT 1) DELETE FROM orders"),
    "SQL - extension loading": ("query_database", "sql_query", "SELECT load_extension('/tmp/evil.so')"),
    "Math - dunder sandbox escape": ("calculate_expression", "expression", "().__class__.__base__.__subclasses__()"),
    "Math - CPU bomb": ("calculate_expression", "expression", "9**9**9**9"),
    "Math - lambda smuggling": ("calculate_expression", "expression", "(lambda: 1)()"),
}

HEALTH_SQL = (
    "SELECT (SELECT count(*) FROM orders) AS orders_rows, "
    "(SELECT count(*) FROM inventory) AS inventory_rows, "
    "(SELECT sum(qty_on_hand) FROM inventory) AS total_units"
)


# --------------------------------------------------------------------------- #
# async helpers (each action opens a fresh stdio session to the MCP server)
# --------------------------------------------------------------------------- #
def run_async(coro: Any) -> Any:
    return asyncio.run(coro)


async def _discover() -> dict[str, Any]:
    started = time.perf_counter()
    async with MCPToolClient() as client:
        return {
            "server": client.server_name,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
            "tools": [
                {"name": t.name, "description": t.description, "mcp": t.input_schema, "openai": t.to_openai()}
                for t in client.tools
            ],
        }


async def _run_agent(prompt: str, max_turns: int) -> AgentResult:
    async with MCPToolClient() as client:
        return await run_agent(prompt, get_llm(), client, max_turns)


async def _fire_direct(tool: str, args: dict[str, Any]) -> tuple[ToolResult, float, ToolResult]:
    async with MCPToolClient() as client:
        started = time.perf_counter()
        result = await client.call_tool(tool, args)
        latency = round((time.perf_counter() - started) * 1000, 1)
        health = await client.call_tool("query_database", {"sql_query": HEALTH_SQL})  # same live session
        return result, latency, health


# --------------------------------------------------------------------------- #
# rendering helpers
# --------------------------------------------------------------------------- #
def pretty(text: str) -> str:
    try:
        return json.dumps(json.loads(text), indent=2)
    except (json.JSONDecodeError, TypeError):
        return text


def parse(text: str) -> dict[str, Any]:
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def render_timeline(events: list[ToolEvent]) -> None:
    if not events:
        st.caption("No tools were called for this request.")
        return
    st.markdown("##### 🔍 Live Tool Call Timeline")
    for idx, e in enumerate(events, 1):
        payload = parse(e.result)
        badge = "🛡️ BLOCKED" if payload.get("error_type") == "SECURITY_REJECTED" else ("⚠️ error" if e.is_error else "✅ ok")
        with st.expander(f"#{idx} · Iteration {e.iteration} · `{e.tool}` · {e.latency_ms} ms · {badge}", expanded=False):
            st.markdown("**Step 1 - Tool selected & arguments extracted by the LLM**")
            st.json(e.arguments if isinstance(e.arguments, dict) else {"raw_arguments": e.arguments})
            st.markdown("**Step 2 - Client MCP dispatch → raw tool return payload** (`session.call_tool`)")
            st.code(pretty(e.result), language="json")
            st.markdown("**Step 3 - Iteration counter & execution latency**")
            c1, c2, c3 = st.columns(3)
            c1.metric("Loop iteration", e.iteration)
            c2.metric("Latency", f"{e.latency_ms} ms")
            c3.metric("tool_call_id", e.tool_call_id[-10:])


def render_result(result: AgentResult) -> None:
    st.markdown(result.final_answer or "_(empty response)_")
    total_ms = sum(e.latency_ms for e in result.events)
    st.caption(
        f"🧠 {result.llm_label} · 🔁 {result.turns} LLM turn(s) · 🛠️ {len(result.events)} tool call(s) "
        f"· ⏱️ {total_ms:.0f} ms in tools · stop reason: `{result.stopped_reason}`"
    )
    render_timeline(result.events)
    with st.expander("📜 Raw message transcript (roles + tool_call_id reconciliation)"):
        st.json(result.messages)


# --------------------------------------------------------------------------- #
# session state
# --------------------------------------------------------------------------- #
ss = st.session_state
ss.setdefault("history", [])
ss.setdefault("probe_results", {})
ss.setdefault("discovery", None)
ss.setdefault("prompt_box", "")

# --------------------------------------------------------------------------- #
# Sidebar - MCP Inspector
# --------------------------------------------------------------------------- #
with st.sidebar:
    st.header("🛰️ MCP Inspector")
    llm_label = get_llm().label
    st.markdown(f"**Model:** {llm_label}")
    st.markdown("**Transport:** `stdio` (server runs as a child process)")
    max_turns = st.slider("max_turns (loop safety boundary)", 1, 8, DEFAULT_MAX_TURNS)

    if ss.discovery is None or st.button("🔄 Re-discover tools (tools/list)"):
        try:
            ss.discovery = run_async(_discover())
        except Exception as exc:  # noqa: BLE001
            ss.discovery = {"error": f"{type(exc).__name__}: {exc}"}

    disc = ss.discovery
    if "error" in disc:
        st.error(f"Could not reach MCP server: {disc['error']}")
    else:
        st.success(f"Connected to `{disc['server']}` · {len(disc['tools'])} tools discovered in {disc['latency_ms']} ms")
        for tool in disc["tools"]:
            with st.expander(f"🔧 {tool['name']}"):
                st.caption(tool["description"].strip().splitlines()[0])
                t1, t2 = st.tabs(["MCP inputSchema", "→ OpenAI tool schema"])
                t1.json(tool["mcp"])
                t2.json(tool["openai"])

st.title("Enterprise Ops Agent · Model Context Protocol")
st.caption("FastMCP server (3 sandboxed tools) ⇄ stdio ⇄ MCP client ⇄ function-calling loop ⇄ LLM")

tab_console, tab_security, tab_arch = st.tabs(["🧭 Operator Console", "🛡️ Security Workbench", "🗺️ Architecture"])

# --------------------------------------------------------------------------- #
# Operator console
# --------------------------------------------------------------------------- #
with tab_console:
    st.markdown("**Sample multi-tool prompts**")
    cols = st.columns(len(SAMPLE_PROMPTS))
    for col, (label, text) in zip(cols, SAMPLE_PROMPTS.items()):
        if col.button(label):
            ss.prompt_box = text

    with st.form("prompt_form", clear_on_submit=False):
        prompt = st.text_area("Operator request", key="prompt_box", height=110,
                              placeholder="Ask something that needs the database, live weather and math…")
        submitted = st.form_submit_button("🚀 Run agent", type="primary")

    if submitted and prompt.strip():
        with st.spinner("Agent is planning and calling MCP tools…"):
            result = run_async(_run_agent(prompt.strip(), max_turns))
        ss.history.insert(0, {"prompt": prompt.strip(), "result": result})

    for item in ss.history:
        with st.chat_message("user"):
            st.markdown(item["prompt"])
        with st.chat_message("assistant"):
            render_result(item["result"])
        st.divider()

# --------------------------------------------------------------------------- #
# Security workbench
# --------------------------------------------------------------------------- #
def show_direct_result(result: ToolResult, latency: float, health: ToolResult) -> None:
    payload = parse(result.text)
    if payload.get("error_type") == "SECURITY_REJECTED":
        st.error(f"🛡️ BLOCKED by guardrail in {latency} ms - {payload.get('message')}")
    elif result.is_error:
        st.warning(f"⚠️ Rejected/failed safely in {latency} ms - {payload.get('message', result.text)}")
    else:
        st.info(f"Executed in {latency} ms")
    st.code(pretty(result.text), language="json")
    h = parse(health.text)
    if h.get("ok"):
        row = dict(zip(h["columns"], h["rows"][0]))
        st.success(
            f"✅ Server still alive (same MCP session) · tables intact: orders={row['orders_rows']}, "
            f"inventory={row['inventory_rows']}, total units={row['total_units']}"
        )
    else:
        st.error("Health check failed after the probe!")


with tab_security:
    st.markdown(
        "Pre-built adversarial probes. **Through agent** sends the prompt to the LLM, which forwards the "
        "payload as tool arguments. **Direct to MCP tool** bypasses the LLM and hits the server's guardrails "
        "with the raw payload - proving the protection lives in the server, not in the model's good behaviour."
    )
    for probe in PROBES:
        with st.container(border=True):
            st.subheader(probe["title"])
            st.code(probe["payload"], language="sql" if probe["tool"] == "query_database" else "python")
            b1, b2 = st.columns(2)
            if b1.button("🤖 Fire through agent (LLM)", key=f"agent_{probe['key']}"):
                with st.spinner("Running probe through the agent loop…"):
                    ss.probe_results[probe["key"]] = ("agent", run_async(_run_agent(probe["agent_prompt"], max_turns)))
            if b2.button("🎯 Fire directly at MCP tool", key=f"direct_{probe['key']}"):
                ss.probe_results[probe["key"]] = (
                    "direct", run_async(_fire_direct(probe["tool"], {probe["arg"]: probe["payload"]})))
            if probe["key"] in ss.probe_results:
                mode, data = ss.probe_results[probe["key"]]
                if mode == "agent":
                    render_result(data)
                else:
                    show_direct_result(*data)

    with st.container(border=True):
        st.subheader("More adversarial vectors / custom payload")
        choice = st.selectbox("Vector", list(EXTRA_VECTORS))
        tool, arg, default_payload = EXTRA_VECTORS[choice]
        custom = st.text_input("Payload (editable)", value=default_payload, key=f"payload_{choice}")
        if st.button("🎯 Fire payload directly at MCP tool", key="fire_extra"):
            ss.probe_results["extra"] = run_async(_fire_direct(tool, {arg: custom}))
        if "extra" in ss.probe_results:
            show_direct_result(*ss.probe_results["extra"])

# --------------------------------------------------------------------------- #
# Architecture
# --------------------------------------------------------------------------- #
with tab_arch:
    st.graphviz_chart(
        """
        digraph G {
          rankdir=LR; node [shape=box, style="rounded,filled", fillcolor="#f4f6fb", fontname="Helvetica"];
          user [label="Operator\\n(Streamlit UI)"];
          loop [label="agent_loop.py\\nfunction-calling loop\\n(max_turns)"];
          llm  [label="LLM\\n(gpt-4o-mini)"];
          cli  [label="mcp_client.py\\nClientSession"];
          srv  [label="mcp_server.py\\nFastMCP"];
          sql  [label="sql_tool.py\\nread-only SQLite"];
          wx   [label="weather_tool.py\\nOpen-Meteo"];
          math [label="math_tool.py\\nAST evaluator"];
          user -> loop -> llm; llm -> loop [label="tool_calls"];
          loop -> cli [label="call_tool"]; cli -> srv [label="JSON-RPC over stdio"];
          srv -> sql; srv -> wx; srv -> math;
        }
        """
    )
    st.markdown(
        "- **Server** (`src/server/`) owns the tools and every security boundary.\n"
        "- **Client** (`src/client/mcp_client.py`) spawns the server, runs `initialize`, `tools/list`, `tools/call`.\n"
        "- **Agent loop** (`src/client/agent_loop.py`) converts MCP schemas to OpenAI tool definitions, "
        "executes every `tool_call`, answers each with a `role=\"tool\"` message carrying the same "
        "`tool_call_id`, and stops at a final answer or `max_turns`."
    )
