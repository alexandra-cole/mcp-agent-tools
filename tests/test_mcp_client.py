"""Client <-> server tests over the real stdio transport.

The MCP server is spawned as a real child process. The LLM is replaced by a
scripted fake so these tests are deterministic and need no API key.
"""

import json

from src.client.agent_loop import run_agent
from src.client.mcp_client import MCPToolClient

EXPECTED_TOOLS = {"query_database", "get_current_weather", "calculate_expression"}

# NOTE: each test opens its own session with `async with` (instead of an async
# yield-fixture) because the stdio transport's anyio cancel scope must be
# entered and exited in the same task.


# --------------------------------------------------------------------------- #
# Test 4 - Dynamic tool discovery
# --------------------------------------------------------------------------- #
async def test_dynamic_tool_discovery():
    async with MCPToolClient() as mcp_client:
        _assert_discovery(mcp_client)


def _assert_discovery(mcp_client):
    assert mcp_client.server_name == "enterprise-ops-tools"
    assert {t.name for t in mcp_client.tools} == EXPECTED_TOOLS

    for tool in mcp_client.tools:
        schema = tool.input_schema
        assert schema["type"] == "object"
        assert len(schema["required"]) == 1
        arg = schema["required"][0]
        assert schema["properties"][arg]["type"] == "string"
        assert len(tool.description) > 40  # descriptive docstrings reach the LLM

    # MCP inputSchema -> OpenAI Chat Completions tool definition
    for spec in mcp_client.openai_tools():
        assert spec["type"] == "function"
        assert set(spec["function"]) == {"name", "description", "parameters"}
        assert spec["function"]["parameters"]["type"] == "object"


# --------------------------------------------------------------------------- #
# Test 5 - Multi-step chained loop (SQL lookup -> math on its result)
# --------------------------------------------------------------------------- #
class ScriptedLLM:
    """Fake LLM that plans a 2-tool chain, reading real tool output in between."""

    label = "scripted-test-llm"

    def __init__(self):
        self.turn = 0
        self.seen_tools = None

    async def complete(self, messages, tools):
        self.turn += 1
        self.seen_tools = tools
        if self.turn == 1:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_sql_1", "type": "function",
                "function": {"name": "query_database",
                             "arguments": json.dumps({"sql_query": "SELECT order_total FROM orders WHERE order_id = 4492"})},
            }]}
        if self.turn == 2:
            last = messages[-1]
            assert last["role"] == "tool" and last["tool_call_id"] == "call_sql_1"
            total = json.loads(last["content"])["rows"][0][0]
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_math_1", "type": "function",
                "function": {"name": "calculate_expression",
                             "arguments": json.dumps({"expression": f"{total} * 0.035"})},
            }]}
        result = json.loads(messages[-1]["content"])["result"]
        return {"role": "assistant", "content": f"Insurance for order 4492 is ${result:.2f}."}


async def test_multi_step_chained_loop():
    llm = ScriptedLLM()
    async with MCPToolClient() as mcp_client:
        result = await run_agent("Insurance at 3.5% for order 4492?", llm, mcp_client, max_turns=5)

    assert result.stopped_reason == "final_answer"
    assert result.turns <= 3
    assert result.messages[-1]["role"] == "assistant"
    assert result.final_answer == "Insurance for order 4492 is $349.99."
    assert [e.tool for e in result.events] == ["query_database", "calculate_expression"]
    # every tool_call_id is answered by exactly one role="tool" message
    tool_msgs = [m for m in result.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_sql_1", "call_math_1"]
    assert {t["function"]["name"] for t in llm.seen_tools} == EXPECTED_TOOLS


# --------------------------------------------------------------------------- #
# Loop robustness: hard max_turns boundary + graceful bad tool calls
# --------------------------------------------------------------------------- #
class LoopingLLM:
    label = "looping-test-llm"

    def __init__(self):
        self.calls = 0

    async def complete(self, messages, tools):
        self.calls += 1
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": f"a{self.calls}", "type": "function",
             "function": {"name": "calculate_expression", "arguments": '{"expression": "1+1"}'}},
            {"id": f"b{self.calls}", "type": "function",
             "function": {"name": "no_such_tool", "arguments": "{}"}},
            {"id": f"c{self.calls}", "type": "function",
             "function": {"name": "query_database", "arguments": "not json"}},
        ]}


async def test_loop_enforces_max_turns_and_survives_bad_calls():
    llm = LoopingLLM()
    async with MCPToolClient() as mcp_client:
        result = await run_agent("loop forever", llm, mcp_client, max_turns=3)
        # server process is still healthy afterwards
        ok = await mcp_client.call_tool("calculate_expression", {"expression": "6*7"})

    assert result.stopped_reason == "max_turns"
    assert llm.calls == 3
    assert len(result.events) == 9  # all parallel calls answered, not just the first
    errors = {e.tool: json.loads(e.result)["error_type"] for e in result.events if e.is_error}
    assert errors == {"no_such_tool": "UNKNOWN_TOOL", "query_database": "BAD_ARGUMENTS"}
    assert json.loads(ok.text)["result"] == 42
