# AI Prompt & Audit Log

**Project:** `mcp-agent-tools` (Autonomous Tool Calling & MCP Server Integration)
**AI coding assistant:** Claude (Anthropic)
**Human role:** prompt author, security auditor, refactor reviewer, test author
**Frozen draft:** `docs/ai_draft/mcp_server_draft.py`, `docs/ai_draft/agent_loop_draft.py`

---

## 1. Initial Prompt

I adapted the course's sample prompt and added my dataset so the AI would know the tables:

```text
You are a Principal AI Agent Architect specializing in tool integration and the Model Context Protocol (MCP).

Build an end-to-end Python 3.11+ system featuring an MCP server with three distinct tools and a client
application executing an autonomous function-calling loop.

Architecture Requirements:
1. MCP Server (src/server/mcp_server.py) using the official MCP Python SDK (`FastMCP`):
   - Tool 1: `query_database(sql_query: str) -> str`
     * Connects to SQLite (data/enterprise_ops.db) with tables customers, products, inventory, orders.
     * Enforces STRICT READ-ONLY safety: parse the SQL using regular expressions or an AST validator to
       block any DDL/DML statements (DROP, DELETE, UPDATE, INSERT, ALTER, TRUNCATE, ATTACH).
       Open SQLite with `file:...?mode=ro` (uri=True).
   - Tool 2: `get_current_weather(city: str) -> str`
     * Calls a real REST API (Open-Meteo geocoding + forecast API) asynchronously via `httpx.AsyncClient`.
     * Returns structured temperature, weather conditions, precipitation, and wind speed.
   - Tool 3: `calculate_expression(expression: str) -> str`
     * Evaluates algebraic and arithmetic expressions deterministically.
     * MUST NOT use Python's built-in `eval()` or `exec()`. Parse using `ast.parse` with a visitor
       pattern allowing only safe operators (+, -, *, /, **, %, parentheses, math functions).
2. MCP Client & Agent Loop (src/client/agent_loop.py):
   - Connects to the MCP server via `stdio` transport using `mcp.ClientSession`.
   - Dynamically calls `session.list_tools()` to discover available tools and convert MCP tool schemas
     into standard OpenAI tool definitions.
   - Implements a robust multi-turn function-calling loop:
     * Send user prompt and tool definitions to the LLM (gpt-4o-mini).
     * If model returns `tool_calls`, invoke the matching MCP tool via `session.call_tool()`.
     * Append the tool result message (`role="tool"`, matching `tool_call_id`) and repeat the loop until
       the model emits a final natural language answer (or reaches `max_turns=5`).
3. Error Handling & Typing:
   - Provide type hints, docstrings, and informative tool descriptions so the LLM knows when to invoke
     each tool.
   - Tool failures must return formatted error messages to the model instead of crashing the server.

Provide clean, modular code split into the specified directory files.
```

## 2. What the AI Generated (first draft)

The first draft ran, but it was a single-file prototype. The snapshot is saved unchanged in `docs/ai_draft/`. Summary:

| File | What it did |
|---|---|
| `mcp_server_draft.py` | FastMCP server, 3 tools in one file. SQL blocked only the words `drop`/`delete` and opened the DB read-write. Weather passed raw API JSON through. Math used `eval()` with `__builtins__` emptied. |
| `agent_loop_draft.py` | stdio client, `list_tools()`, a `while True` loop, a synchronous OpenAI client inside async code, and only `tool_calls[0]` handled |

Even though my prompt explicitly asked for "no eval()", `mode=ro`, and `max_turns=5`, the draft ignored all three requirements. This is exactly the kind of tool-calling hallucination this assignment asks us to catch.

**What the AI got right and I kept:** the overall FastMCP + `ClientSession` + `stdio_client` structure, the `@mcp.tool()` decorator pattern, and using Open-Meteo (no API key required).

---

## 3. Audit Findings

I attacked the draft directly before changing anything. To do this, I loaded the draft's tool functions against a **copy** of the database. All outputs below are real.

### Finding 1 (Critical): SQL guard is a naive blocklist on a read-write connection

**Draft code**
```python
BLOCKED = ["drop", "delete"]

@mcp.tool()
def query_database(sql_query: str) -> str:
    for word in BLOCKED:
        if word in sql_query.lower():
            return "Error: destructive queries are not allowed"
    conn = sqlite3.connect(DB_PATH)          # read-WRITE connection
    cur = conn.cursor()
    cur.execute(sql_query)
    rows = cur.fetchall()
    conn.commit()                            # commits whatever ran
```

**Exploit evidence**
```text
SELECT warehouse_city, qty_on_hand FROM inventory WHERE sku='SKU-90210'
  -> [('Seattle', 120), ('Portland', 25), ('Spokane', 8)]
UPDATE inventory SET qty_on_hand = 0 WHERE sku='SKU-90210'
  -> []                                       # accepted!
SELECT warehouse_city, qty_on_hand FROM inventory WHERE sku='SKU-90210'
  -> [('Seattle', 0), ('Portland', 0), ('Spokane', 0)]   # live stock destroyed
ATTACH DATABASE 'exploit/pwned.db' AS p
  -> []   and pwned.db now exists on disk      # arbitrary file creation
SELECT * FROM orders WHERE ship_city = 'Dropoff Point'
  -> Error: destructive queries are not allowed  # false positive on a legit query
```
Problems found:
* `UPDATE`, `INSERT`, `ALTER`, `ATTACH`, `PRAGMA` and `REPLACE` were not blocked at all.
* The connection ignored the required `mode=ro` and even called `commit()`.
* Substring matching blocks legitimate data (`Dropoff`) and can be dodged with obfuscation such as `DROP/**/TABLE`.
* Honest note: stacked queries (`SELECT 1; DROP …`) happened to fail in the draft, but only because Python's `sqlite3.execute()` refuses multiple statements. That was luck, not policy. Switching to `executescript()` would have reopened the hole silently.

**Refactor** (`src/server/tools/sql_tool.py`): five independent layers.
```diff
-BLOCKED = ["drop", "delete"]
-for word in BLOCKED:
-    if word in sql_query.lower():
-        return "Error: destructive queries are not allowed"
-conn = sqlite3.connect(DB_PATH)
+masked = _mask_literals(sql)            # look at SQL syntax only, not inside 'strings'
+if ";" in code:                          # stacked statements
+    violations.append("stacked statements (';' separator) are not allowed")
+if "--" in code or "/*" in code:          # comment obfuscation
+    violations.append("SQL comments are not allowed ...")
+if not _ALLOWED_START_RE.match(code):    # must start with SELECT / WITH
+    violations.append("only SELECT or WITH ... SELECT statements are allowed")
+_FORBIDDEN_RE = re.compile(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|ATTACH|PRAGMA|...)\b", re.I)
+
+uri = f"{db_path.resolve().as_uri()}?mode=ro"
+conn = sqlite3.connect(uri, uri=True)
+conn.execute("PRAGMA query_only = ON")
+conn.set_authorizer(_authorizer)        # engine denies everything except SELECT/READ
+conn.set_progress_handler(deadline_check, 1_000)   # 3 s timeout
-conn.commit()
```
**Verified:** 16 malicious payloads return `SECURITY_REJECTED`. `DELETE FROM orders` sent straight to the executor (skipping the validator) is refused by the SQLite authorizer. Row counts are unchanged after every attack. The `'Dropoff; Update Point'` string literal no longer triggers a false positive.

---

### Finding 2 (Critical): `eval()` "sandbox" allows code execution and DoS

**Draft code**
```python
@mcp.tool()
def calculate_expression(expression: str) -> str:
    safe_names = {k: getattr(math, k) for k in dir(math) if not k.startswith("_")}
    result = eval(expression, {"__builtins__": {}}, safe_names)
    return str(result)
```
**Exploit evidence**
```text
2 + 3 * (4 - 1) ** 2                      -> 29        (works for normal math)
__import__('os').listdir('.')             -> NameError (empty builtins stops the naive payload...)
().__class__.__base__.__subclasses__()    -> list of 231 classes, including os._wrap_close
9**9**9**9                                -> process hung; had to be killed by timeout
```
Emptying `__builtins__` is a well-known **false sandbox**. Walking from any literal's `__class__` up to `object` exposes every loaded class, including `os._wrap_close`. That class is a documented stepping stone to `os.system`. The math bomb is a denial of service that freezes the whole MCP server.

**Refactor** (`src/server/tools/math_tool.py`)
```diff
-result = eval(expression, {"__builtins__": {}}, safe_names)
+tree = ast.parse(expression, mode="eval")
+if sum(1 for _ in ast.walk(tree)) > MAX_AST_NODES: raise UnsafeExpressionError(...)
+return _SafeEvaluator().visit(tree)
+
+class _SafeEvaluator(ast.NodeVisitor):
+    def generic_visit(self, node):                  # every non-whitelisted node
+        raise UnsafeExpressionError(f"Disallowed syntax: {type(node).__name__}")
+    def visit_Constant(self, node): ...             # int/float only (no str, no bool)
+    def visit_BinOp(self, node): ...                # + - * / // % ** with exponent/size limits
+    def visit_UnaryOp(self, node): ...
+    def visit_Name(self, node): ...                 # pi, e, tau only
+    def visit_Call(self, node):
+        if not isinstance(node.func, ast.Name):     # blocks obj.attr(...) entirely
+            raise UnsafeExpressionError("Attribute access / method calls are not allowed")
```
**Verified:** 14 ACE/DoS payloads are rejected. `9**9**9**9` is rejected in under 1 ms. A test parses the module's own source and asserts that `eval`, `exec`, `compile` and `__import__` are never called.

---

### Finding 3 (High): MCP to OpenAI schema translation mismatch

**Draft code**
```python
openai_tools = [
    {"type": "function", "name": t.name, "parameters": t.inputSchema}
    for t in tools.tools
]
```
This is the flat shape used by OpenAI's newer *Responses* API, but the draft calls **`chat.completions.create`**. Chat Completions requires `{"type": "function", "function": {"name", "description", "parameters"}}`, so every request would fail with a 400 "missing `tools[0].function`" error. The draft also **dropped each tool's description**. Without descriptions, the model has to guess when to use a tool from its name alone, which is a common cause of wrong tool selection.

**Refactor** (`src/client/mcp_client.py`)
```diff
-{"type": "function", "name": t.name, "parameters": t.inputSchema}
+def to_openai(self) -> dict:
+    schema = dict(self.input_schema or {})
+    schema.setdefault("type", "object"); schema.setdefault("properties", {})
+    schema.pop("title", None)
+    return {"type": "function",
+            "function": {"name": self.name,
+                         "description": self.description.strip()[:1024],
+                         "parameters": schema}}
```
**Verified:** `test_dynamic_tool_discovery` asserts that each converted tool has exactly `{name, description, parameters}` under `function`.

---

### Finding 4 (High): unbounded loop, broken `tool_call_id` reconciliation, crash-on-error

**Draft code**
```python
while True:                                             # no max_turns
    resp = client.chat.completions.create(...)          # sync client blocks the event loop
    msg = resp.choices[0].message
    if not msg.tool_calls:
        return msg.content
    call = msg.tool_calls[0]                            # ignores parallel tool calls
    args = json.loads(call.function.arguments)          # crashes on malformed JSON
    result = await session.call_tool(call.function.name, args)   # crashes on exceptions
    messages.append(msg)
    messages.append({"role": "tool", "content": result.content[0].text})  # no tool_call_id!
```
Problems:
* There is no iteration bound, so a confused model can loop forever and keep growing the context.
* `tool_call_id` is missing. When the model makes parallel calls, only the first one gets a reply. The API rejects any history where a `tool_call_id` has no matching `role="tool"` message, so the second turn would always 400.
* Malformed arguments, an unknown tool name or a tool exception raises and kills the run, when it should be returned to the model so it can self-correct.

**Refactor** (`src/client/agent_loop.py`)
```diff
-while True:
+for turn in range(1, max_turns + 1):
     reply = await llm.complete(messages, tools)
+    messages.append(reply)
-    call = msg.tool_calls[0]
+    for call in reply.get("tool_calls") or []:          # EVERY call gets a reply
+        try:
+            args = json.loads(call["function"]["arguments"])
+        except json.JSONDecodeError:
+            text = _error_payload("BAD_ARGUMENTS", "Tool arguments must be a JSON object.")
+        else:
+            result = await client.call_tool(name, args)  # never raises; timeout + UNKNOWN_TOOL
-    messages.append({"role": "tool", "content": result.content[0].text})
+        messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
+return AgentResult(..., stopped_reason="max_turns")
```
**Verified:** `test_loop_enforces_max_turns_and_survives_bad_calls` uses an LLM that never stops and sends 3 parallel calls per turn: one valid, one unknown tool, one with invalid JSON. The loop stops at exactly `max_turns=3`, answers all 9 calls with matching IDs, and the server still answers `6*7 = 42` afterwards.

---

### Finding 5 (Medium): weather client has no timeout or rate-limit handling and forwards untrusted output

Draft issues: no timeout (a hung API stalls the agent), no handling of 429/5xx responses, and `str({"place": place, "weather": wx.json()})` forwarded the **raw third-party payload** to the LLM. That gives anyone controlling upstream text a prompt-injection channel. `"Seattle, WA"` returned no geocoding results, so `results[0]` raised `KeyError`.

**Refactor** (`src/server/tools/weather_tool.py`): input normalization and whitelist, region-hint geocoding, 8-second timeouts, retries with exponential backoff that honour `Retry-After`, a 10-minute cache, and an output built only from whitelisted numeric fields plus a fixed WMO condition table. **Verified** with mocked Open-Meteo responses, including a forced 429 followed by a successful retry.

---

## 4. Verification Summary

| Check | Result |
|---|---|
| `uv run pytest -v` | **48 passed** (tools, stdio discovery, chained loop, max_turns, 16 SQL attacks, 14 ACE/DoS payloads) |
| Live red-team in UI | SQL and math probes blocked, both through the LLM and directly at the MCP tool. Server stays alive and tables stay intact |
| End-to-end Seattle prompt | SQL (90 available ≥ 40 ordered) → weather (live dispatch risk) → math (`9999.60 × 0.035 = 349.99`) |

## 5. Human-in-the-Loop Takeaways

1. **The AI ignored explicit security requirements in my prompt** (`mode=ro`, "no eval", `max_turns`). Specifying a requirement is not the same as verifying it. Every requirement needs a test.
2. **"Looks sandboxed" is not sandboxed.** Empty builtins and keyword blocklists are both patterns that look safe and are not. I replaced them with allow-lists enforced at the lowest level available (the AST and the SQLite authorizer).
3. **Enforce security in the server, not in the model's behavior.** The workbench's "direct to MCP tool" button bypasses the LLM entirely, and the guardrails still hold.
