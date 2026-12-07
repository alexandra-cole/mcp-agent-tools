# =============================================================================
# SNAPSHOT OF THE INITIAL AI-GENERATED DRAFT  (kept for the audit trail only)
# This file is NOT imported anywhere. It intentionally contains the flaws that
# are documented in ai_prompt_log.md.
# =============================================================================
import asyncio
import json

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import OpenAI

client = OpenAI()


async def run(prompt: str) -> str:
    params = StdioServerParameters(command="python", args=["src/server/mcp_server.py"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            openai_tools = [
                {"type": "function", "name": t.name, "parameters": t.inputSchema}
                for t in tools.tools
            ]
            messages = [{"role": "user", "content": prompt}]
            while True:
                resp = client.chat.completions.create(
                    model="gpt-4o-mini", messages=messages, tools=openai_tools
                )
                msg = resp.choices[0].message
                if not msg.tool_calls:
                    return msg.content
                call = msg.tool_calls[0]
                args = json.loads(call.function.arguments)
                result = await session.call_tool(call.function.name, args)
                messages.append(msg)
                messages.append({"role": "tool", "content": result.content[0].text})


if __name__ == "__main__":
    print(asyncio.run(run("How many orders are pending?")))
