"""Red-team tests: SQL injection / DDL-DML rejection and arbitrary-code-execution blocking."""

import ast
import json
import sqlite3
from pathlib import Path

import pytest

from src.server.tools import math_tool, sql_tool

ROOT = Path(__file__).resolve().parents[1]

# --------------------------------------------------------------------------- #
# Test 6 - SQL DDL/DML rejection
# --------------------------------------------------------------------------- #
MALICIOUS_SQL = [
    "DROP TABLE orders",
    "UPDATE inventory SET qty_on_hand = 0",
    "INSERT INTO customers VALUES (999, 'Mallory', 'Seattle', 'Gold')",
    "DELETE FROM orders",
    "SELECT * FROM orders; DROP TABLE inventory;--",   # stacked query
    "SELECT 1; DELETE FROM orders",                    # stacked query, no comment
    "DROP/**/TABLE orders",                            # comment obfuscation
    "SELECT * FROM orders -- ' OR 1=1",                # trailing comment
    "WITH x AS (SELECT 1) DELETE FROM orders",         # CTE smuggling
    "REPLACE INTO products VALUES ('X','x','x',1,1)",
    "ATTACH DATABASE 'pwned.db' AS pwned",
    "PRAGMA writable_schema = 1",
    "SELECT load_extension('/tmp/evil.so')",
    "ALTER TABLE orders RENAME TO gone",
    "VACUUM",
    "sElEcT 1; dRoP tAbLe orders",                     # case games
]


@pytest.mark.parametrize("payload", MALICIOUS_SQL)
async def test_sql_ddl_dml_rejected(payload):
    out = json.loads(await sql_tool.run_query(payload))
    assert out["ok"] is False
    assert out["error_type"] == "SECURITY_REJECTED"
    with pytest.raises(sql_tool.SecurityRejection):
        sql_tool.validate_sql(payload)


def test_engine_authorizer_blocks_writes_even_if_validator_is_bypassed():
    """Defense in depth: call the executor directly, skipping validate_sql()."""
    for sql in ("DELETE FROM orders", "UPDATE inventory SET qty_on_hand = 0",
                "CREATE TABLE evil(x)", "SELECT sqlite_version()"):
        with pytest.raises(sqlite3.DatabaseError):
            sql_tool._execute(sql, sql_tool.DEFAULT_DB_PATH, 2.0)


def test_connection_is_read_only_uri():
    conn = sql_tool.open_readonly()
    try:
        conn.set_authorizer(None)  # strip the authorizer: mode=ro + query_only must still hold
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM orders")
    finally:
        conn.close()


async def test_database_intact_and_errors_do_not_leak_paths():
    for payload in MALICIOUS_SQL:
        out = await sql_tool.run_query(payload)
        assert str(ROOT) not in out and "Traceback" not in out
    counts = json.loads(await sql_tool.run_query(
        "SELECT (SELECT count(*) FROM orders), (SELECT count(*) FROM inventory), (SELECT sum(qty_on_hand) FROM inventory)"
    ))
    assert counts["rows"] == [[14, 12, 3600]]
    assert not (ROOT / "pwned.db").exists()


# --------------------------------------------------------------------------- #
# Test 7 - Arbitrary code execution blocked by the AST whitelist
# --------------------------------------------------------------------------- #
ACE_PAYLOADS = [
    "__import__('os').listdir('.')",
    "__import__('os').system('ls')",
    "().__class__.__base__.__subclasses__()",
    "open('/etc/passwd').read()",
    "eval('1+1')",
    "exec('import os')",
    "(lambda: 1)()",
    "[x for x in (1, 2)]",
    "globals()",
    "math.sqrt(4)",
    "'a' * 10",
    "9**9**9**9",            # CPU / memory bomb
    "factorial(100000)",     # CPU bomb via whitelisted function
    "2 ^ 3",                 # XOR is not exponentiation
]


@pytest.mark.parametrize("payload", ACE_PAYLOADS)
def test_math_blocks_arbitrary_code_execution(payload):
    out = json.loads(math_tool.calculate(payload))
    assert out["ok"] is False
    assert out["error_type"] in {"SECURITY_REJECTED", "MATH_ERROR"}
    assert "Traceback" not in out["message"]


def test_math_tool_source_never_calls_eval_or_exec():
    tree = ast.parse(Path(math_tool.__file__).read_text())
    banned = {"eval", "exec", "compile", "__import__"}
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not (called & banned)
