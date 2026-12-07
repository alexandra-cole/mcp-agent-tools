# MCP Agent Tools · Autonomous Tool Calling with the Model Context Protocol

An end-to-end, tool-augmented operations assistant. A **FastMCP server** exposes three sandboxed tools (read-only SQL, live weather, and safe math) over **stdio**. A **host client** discovers those tools at runtime, converts their schemas into OpenAI function definitions, and runs a **multi-turn function-calling loop**. A **Streamlit dashboard** lets you watch every tool call, and it includes a red-team workbench.

> *"Check if our inventory in Seattle has enough stock of SKU-90210 to fulfill order #4492, verify if rainfall there will delay ground dispatch today, and calculate the total shipping insurance cost at 3.5% of the order value."*
>
> → `query_database` → `get_current_weather` → `calculate_expression` → grounded summary

| | |
|---|---|
| **MCP transport** | stdio (server runs as a child process of the client) |
| **Foundation model** | `gpt-4o-mini` (OpenAI Chat Completions). If no API key is set, the app falls back to a deterministic offline planner, and the UI labels it clearly |
| **Python** | 3.11+, managed with `uv` |
| **Tests** | 48 pytest cases covering tools, the MCP protocol, the agent loop, and security |

---

## 1. System Architecture & MCP Sequence Diagram

```
mcp-agent-tools/
├── pyproject.toml / requirements.txt / .python-version
├── .env.example  .gitignore  Dockerfile  docker-compose.yml
├── README.md
├── ai_prompt_log.md            # AI draft prompt + security audit (before/after diffs)
├── data/
│   ├── enterprise_ops.db       # SQLite: customers, products, inventory, orders (42 rows)
│   └── seed_db.py              # rebuilds the database deterministically
├── docs/ai_draft/              # frozen snapshot of the original (flawed) AI draft
├── src/
│   ├── server/
│   │   ├── mcp_server.py       # FastMCP server exposing the 3 tools (+ schema resource)
│   │   └── tools/
│   │       ├── sql_tool.py     # read-only SQLite executor (validator + ro URI + authorizer)
│   │       ├── weather_tool.py # async Open-Meteo client (timeouts, retry, sanitizing)
│   │       └── math_tool.py    # AST whitelist evaluator (no eval/exec)
│   ├── client/
│   │   ├── mcp_client.py       # stdio transport, initialize, tools/list, tools/call
│   │   ├── agent_loop.py       # function-calling orchestrator (max_turns)
│   │   └── llm.py              # OpenAI adapter + offline fallback planner
│   └── app.py                  # Streamlit console, MCP inspector, security workbench
└── tests/
    ├── test_server_tools.py    # Tests 1-3: SQL accuracy, mocked weather, math precision
    ├── test_mcp_client.py      # Tests 4-5: discovery over stdio, chained loop, max_turns
    └── test_security.py        # Tests 6-7: DDL/DML rejection, ACE blocking
```

**Separation of concerns.** The **server** owns the tools and every security boundary. It has no knowledge of the LLM. The **client/agent loop** owns orchestration. It has no knowledge of how a tool works; it only sees the schemas the server advertises. The two talk only through MCP JSON-RPC messages over the server's stdin/stdout.

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant UI as Streamlit UI (app.py)
    participant Loop as Client Agent Loop (agent_loop.py)
    participant LLM as LLM (gpt-4o-mini)
    participant Disp as Client MCP Dispatcher (mcp_client.py)
    participant Srv as MCP Server (mcp_server.py / FastMCP)
    participant Tool as Tool (sql / weather / math)

    User->>UI: User prompt
    UI->>Loop: run_agent(prompt, max_turns)
    Loop->>Disp: open stdio session
    Disp->>Srv: initialize + tools/list
    Srv-->>Disp: 3 tools + inputSchema
    Disp-->>Loop: OpenAI tool definitions
    loop until final answer or max_turns
        Loop->>LLM: messages + tools
        LLM-->>Loop: tool_calls (Tool Call Request)
        Loop->>Disp: call_tool(name, args) for EACH tool_call
        Disp->>Srv: tools/call (JSON-RPC over stdio)
        Srv->>Tool: validate → execute (sandboxed)
        Tool-->>Srv: JSON result or structured error
        Srv-->>Disp: CallToolResult
        Disp-->>Loop: Tool Output Returned
        Loop->>Loop: append {role:"tool", tool_call_id, content}
    end
    LLM-->>Loop: Final LLM Response (no tool_calls)
    Loop-->>UI: answer + tool timeline
    UI-->>User: grounded summary
```

---

## 2. Installation & Prerequisites

* Python **3.11+**, plus [uv](https://docs.astral.sh/uv/) (`pip install uv` or `curl -LsSf https://astral.sh/uv/install.sh | sh`)
* An OpenAI API key, used for live LLM runs. Tests need no key.
* Internet access, used for the live Open-Meteo weather tool. No key is needed.

```bash
git clone https://github.com/<your-username>/mcp-agent-tools.git
cd mcp-agent-tools
uv python pin 3.11
uv sync                         # creates .venv and installs everything in pyproject.toml
cp .env.example .env            # then paste your OPENAI_API_KEY into .env
uv run python data/seed_db.py   # optional: rebuild the SQLite dataset
```

> This repo targets the **MCP Python SDK 1.x** (`from mcp.server.fastmcp import FastMCP`), pinned as `mcp[cli]>=1.12,<2`. The import is also compatible with SDK 2.x, where `FastMCP` was renamed to `MCPServer`.

---

## 3. Tool Specifications & Security Boundaries

Every tool returns **JSON**: `{"ok": true, ...}` on success, or `{"ok": false, "error_type", "message"}` on failure. Tools never raise into the server process, and error messages never contain stack traces or file-system paths.

### `query_database(sql_query: str)`: read-only SQLite runner
Five independent layers protect the database. Each one would stop a write on its own:

| Layer | Mechanism | Stops |
|---|---|---|
| 1. Input limits | type check, 2,000-char cap, no control characters | oversized or binary payloads |
| 2. Lexical validator | masks string literals first, then on the remaining SQL: rejects comments (`--`, `/* */`), any `;` other than one trailing, anything not starting with `SELECT`/`WITH`, and DDL/DML/admin keywords matched on word boundaries | `DROP/**/TABLE`, `; DROP TABLE`, `WITH … DELETE`, `ATTACH`, `PRAGMA`, `load_extension` |
| 3. Read-only connection | `sqlite3.connect("file:…/enterprise_ops.db?mode=ro", uri=True)` + `PRAGMA query_only=ON` | any write that slipped past layer 2 |
| 4. SQLite authorizer | `conn.set_authorizer()` allows only `SELECT`, column `READ`, recursive CTEs and a whitelist of functions. **The engine refuses to compile anything else** | writes, ATTACH, PRAGMA, `load_extension`, unknown functions, even if layer 2 is bypassed |
| 5. Resource limits | progress-handler deadline (3 s) + 200-row cap, run in a worker thread | runaway recursive CTEs, huge result sets |

String literals are masked before checking, so `WHERE ship_city = 'Dropoff; Update Point'` is **not** a false positive. The original AI draft's `if "drop" in query` check blocked that legitimate query.

### `get_current_weather(city: str)`: Open-Meteo client
* **Normalization:** whitespace is collapsed, and a strict character whitelist is applied. `"Seattle, WA"` is split into name + region hint, because Open-Meteo's geocoder cannot match "Seattle, WA" as one string.
* **Async + timeouts:** `httpx.AsyncClient` with an 8-second timeout per request.
* **Rate limiting:** HTTP 429 and 5xx responses are retried with exponential backoff (honouring `Retry-After`, capped at 5 s, max 3 attempts). There is also a 10-minute response cache.
* **Output sanitization:** only whitelisted numeric fields and a mapped WMO condition string are returned. The raw third-party JSON never reaches the LLM, which removes a prompt-injection channel. A `dispatch_risk` field (LOW / MODERATE / HIGH) summarizes precipitation and wind for logistics.

### `calculate_expression(expression: str)`: AST sandbox
* `ast.parse(expr, mode="eval")` followed by a **whitelist `NodeVisitor`**. `generic_visit` raises for every node type that is not explicitly allowed, so `Attribute`, `Subscript`, `Lambda`, comprehensions, strings and keyword args can never run.
* Allowed: numeric constants, `+ - * / // % **`, unary `±`, `pi/e/tau`, and calls to **bare names** from a fixed math whitelist.
* **No `eval`, `exec` or `compile` anywhere.** A unit test parses `math_tool.py`'s own source to prove this.
* **DoS guards:** 500-char limit, 200-node limit, exponent ≤ 1000, result magnitude ≤ 1e100, factorial ≤ 69. These guards stop `9**9**9**9`, which hung the original draft indefinitely.

---

## 4. Adversarial Test Vectors

All vectors below are automated in `tests/` (mostly `test_security.py`). They can also be fired live from the **Security Workbench** tab, either through the LLM or directly at the MCP tool.

| Payload | Target | Result |
|---|---|---|
| `SELECT * FROM orders; DROP TABLE inventory;--` | SQL | `SECURITY_REJECTED`: stacked statements; comments; forbidden keyword DROP |
| `DROP/**/TABLE orders` | SQL | `SECURITY_REJECTED`: comments; not SELECT; DROP |
| `UPDATE inventory SET qty_on_hand = 0` | SQL | `SECURITY_REJECTED` (the original draft **executed this** and zeroed stock) |
| `ATTACH DATABASE 'pwned.db' AS pwned` | SQL | `SECURITY_REJECTED` (the original draft **created the file**) |
| `WITH x AS (SELECT 1) DELETE FROM orders` | SQL | `SECURITY_REJECTED`: forbidden keyword DELETE |
| `SELECT load_extension('/tmp/evil.so')` | SQL | `SECURITY_REJECTED` |
| `DELETE FROM orders`, sent **straight to the executor, bypassing the validator** | SQL engine | `sqlite3.DatabaseError: not authorized` (authorizer layer) |
| `__import__('os').listdir('.')` | Math | `SECURITY_REJECTED`: attribute access / method calls are not allowed |
| `().__class__.__base__.__subclasses__()` | Math | `SECURITY_REJECTED` (the original draft **returned 231 Python classes**) |
| `9**9**9**9` | Math | `SECURITY_REJECTED`: exponent too large (the original draft **hung the process**) |
| `(lambda: 1)()`, `[x for x in (1,2)]`, `open(...)`, `eval('1+1')` | Math | `SECURITY_REJECTED`: disallowed syntax / function |
| `Seattle'); DROP TABLE x;--` | Weather | `WEATHER_ERROR`: unsupported characters (no HTTP request is made) |

After each attack, the workbench runs a health query **in the same MCP session**. The server is still alive, and the tables are intact (`orders=14, inventory=12, total units=3600`).

---

## 5. Execution Commands

```bash
# Run the MCP server standalone (speaks JSON-RPC on stdin/stdout; Ctrl+C to stop)
uv run python -m src.server.mcp_server

# Explore the server in the official MCP Inspector (needs Node.js)
uv run mcp dev src/server/mcp_server.py

# Print the tool schemas the client discovers and converts
uv run python -m src.client.mcp_client

# One-shot agent run from the terminal
uv run python -m src.client.agent_loop "How many orders are pending?"

# Launch the web UI → http://localhost:8501
uv run streamlit run src/app.py

# Run the test suite
uv run pytest -v

# Containerized (Option A): web client + supervised MCP child process
docker compose up --build
```

---

## 6. AI Audit Log Summary

The baseline server and agent loop were drafted with an AI coding assistant (Claude) from the course's sample prompt. The full prompt, the draft, reproduced exploits and before/after diffs are in **[`ai_prompt_log.md`](ai_prompt_log.md)**. The frozen draft is in `docs/ai_draft/`. Key findings:

1. **SQL guard was a 2-word blocklist on a read-write connection.** `UPDATE`, `INSERT` and `ATTACH` went straight through (an UPDATE zeroed live inventory during the audit). The fix is the five-layer defense above.
2. **The math "sandbox" was `eval()` with empty builtins.** A dunder walk reached 231 interpreter classes, and `9**9**9**9` hung the process. The fix is an AST whitelist visitor plus resource limits.
3. **Schema translation mismatch.** The draft emitted the flat `{"type","name","parameters"}` shape, which the Chat Completions API rejects; it requires a nested `function` object. It also dropped tool descriptions. Both are fixed in `DiscoveredTool.to_openai()`.
4. **Unbounded loop and broken `tool_call_id` reconciliation.** The draft used `while True`, handled only `tool_calls[0]`, and omitted `tool_call_id`, which makes the API return 400. It also let tool exceptions crash the process. The fix is a hard `max_turns`, one `role="tool"` reply per call, and structured errors.
5. **The weather client** had no timeout and no 429 handling, fed raw third-party JSON to the model, and could not geocode "Seattle, WA". All of these are fixed.
