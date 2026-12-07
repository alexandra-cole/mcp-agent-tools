"""Read-only SQLite query runner with layered (defense-in-depth) validation.

Security layers, outermost first
--------------------------------
1. Input limits        - type check, max length, no NUL / control characters.
2. Lexical validation  - string literals are masked out, then on the remaining
                         SQL "code" we reject comments (``--``, ``/*``), stacked
                         statements (any ``;`` other than one trailing), require
                         the statement to start with SELECT or WITH, and block
                         every DDL/DML/admin keyword with word-boundary regexes.
3. Read-only connection - ``file:...?mode=ro`` URI + ``PRAGMA query_only = ON``.
4. SQLite authorizer   - the engine itself denies every action except SELECT,
                         column READ, whitelisted FUNCTIONs and recursive CTEs.
                         Even if layer 2 were bypassed, SQLite refuses to
                         compile a write, ATTACH, PRAGMA, etc.
5. Resource limits     - progress-handler deadline (query timeout) and a row cap.
6. Error hygiene       - errors are returned as structured JSON with no stack
                         traces and no file-system paths.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_DB_PATH = ROOT / "data" / "enterprise_ops.db"

MAX_QUERY_CHARS = 2_000
MAX_ROWS = 200
QUERY_TIMEOUT_S = 3.0

FORBIDDEN_KEYWORDS = (
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "UPSERT",
    "TRUNCATE", "ATTACH", "DETACH", "PRAGMA", "VACUUM", "REINDEX", "ANALYZE",
    "GRANT", "REVOKE", "BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE",
    "LOAD_EXTENSION", "WRITEFILE", "READFILE", "FTS3_TOKENIZER",
)
# REPLACE is also a harmless string function, so only "REPLACE INTO" is DML.
_FORBIDDEN_RE = re.compile(
    r"\b(" + "|".join(FORBIDDEN_KEYWORDS) + r"|REPLACE\s+INTO)\b", re.IGNORECASE
)
_ALLOWED_START_RE = re.compile(r"^\s*(SELECT|WITH)\b", re.IGNORECASE)

# Functions the authorizer lets SQLite call. Anything else (e.g. load_extension)
# is denied at compile time by the engine.
ALLOWED_FUNCTIONS = frozenset({
    "abs", "avg", "count", "max", "min", "sum", "total", "round", "length",
    "lower", "upper", "trim", "ltrim", "rtrim", "substr", "substring", "replace",
    "instr", "coalesce", "ifnull", "nullif", "iif", "printf", "format", "date",
    "time", "datetime", "julianday", "strftime", "cast", "group_concat",
    "typeof", "like", "glob", "random",
})


class SecurityRejection(Exception):
    """Raised when a query violates the read-only security policy."""


# --------------------------------------------------------------------------- #
# Layer 1 + 2: lexical validation
# --------------------------------------------------------------------------- #
def _mask_literals(sql: str) -> str:
    """Replace the *contents* of quoted strings/identifiers with spaces.

    This lets the keyword / separator checks look only at real SQL syntax, so a
    value such as ``WHERE note = 'drop off; later'`` is not a false positive,
    while ``'x'; DROP TABLE t`` is still caught.
    Raises SecurityRejection for an unterminated quote.
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`") or ch == "[":
            close = "]" if ch == "[" else ch
            out.append(ch)
            i += 1
            while True:
                if i >= n:
                    raise SecurityRejection("Unterminated quoted string or identifier.")
                if sql[i] == close:
                    # SQL escapes a quote by doubling it: 'it''s'
                    if close != "]" and i + 1 < n and sql[i + 1] == close:
                        out.append("  ")
                        i += 2
                        continue
                    out.append(close)
                    i += 1
                    break
                out.append(" ")
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def validate_sql(sql_query: Any) -> str:
    """Validate a query against the read-only policy.

    Returns the normalized single statement (without a trailing semicolon).
    Raises SecurityRejection with a human-readable reason otherwise.
    """
    if not isinstance(sql_query, str):
        raise SecurityRejection("Query must be a string.")
    sql = sql_query.strip()
    if not sql:
        raise SecurityRejection("Query is empty.")
    if len(sql) > MAX_QUERY_CHARS:
        raise SecurityRejection(f"Query exceeds {MAX_QUERY_CHARS} characters.")
    if any(ord(c) < 32 and c not in "\t\r\n" for c in sql):
        raise SecurityRejection("Query contains control characters.")

    masked = _mask_literals(sql)
    violations: list[str] = []

    # Allow exactly one optional trailing semicolon; any other ';' means stacking.
    code = masked.rstrip()
    if code.endswith(";"):
        code = code[:-1].rstrip()
        sql = sql.rstrip()[:-1].rstrip()
    if ";" in code:
        violations.append("stacked statements (';' separator) are not allowed")

    if "--" in code or "/*" in code or "*/" in code:
        violations.append("SQL comments are not allowed (blocks DROP/**/TABLE obfuscation)")

    if not _ALLOWED_START_RE.match(code):
        violations.append("only SELECT or WITH ... SELECT statements are allowed")

    keywords = sorted({" ".join(m.group(1).upper().split()) for m in _FORBIDDEN_RE.finditer(code)})
    if keywords:
        violations.append("forbidden keyword(s): " + ", ".join(keywords))

    if violations:
        raise SecurityRejection("Rejected: " + "; ".join(violations) + ".")

    return sql


# --------------------------------------------------------------------------- #
# Layer 3 + 4 + 5: hardened read-only connection
# --------------------------------------------------------------------------- #
def _authorizer(action: int, arg1: str | None, arg2: str | None, db: str | None, trig: str | None) -> int:
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_RECURSIVE):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in ALLOWED_FUNCTIONS:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def open_readonly(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open SQLite strictly read-only and install the engine-level authorizer."""
    if not db_path.exists():
        raise FileNotFoundError("database not initialized")
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=QUERY_TIMEOUT_S, check_same_thread=False)
    conn.execute("PRAGMA query_only = ON")
    conn.set_authorizer(_authorizer)
    return conn


def _execute(sql: str, db_path: Path, timeout_s: float) -> dict[str, Any]:
    conn = open_readonly(db_path)
    deadline = time.monotonic() + timeout_s
    # Returning non-zero from the progress handler aborts the running query.
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1_000)
    try:
        cur = conn.execute(sql)
        columns = [d[0] for d in (cur.description or [])]
        rows = cur.fetchmany(MAX_ROWS + 1)
    finally:
        conn.close()
    truncated = len(rows) > MAX_ROWS
    rows = rows[:MAX_ROWS]
    return {
        "ok": True,
        "columns": columns,
        "rows": [list(r) for r in rows],
        "row_count": len(rows),
        "truncated": truncated,
    }


def _error(error_type: str, message: str) -> str:
    return json.dumps({"ok": False, "error_type": error_type, "message": message})


async def run_query(sql_query: str, db_path: Path = DEFAULT_DB_PATH, timeout_s: float = QUERY_TIMEOUT_S) -> str:
    """Validate and run a read-only query. Always returns a JSON string, never raises."""
    try:
        sql = validate_sql(sql_query)
    except SecurityRejection as exc:
        return _error("SECURITY_REJECTED", str(exc))

    try:
        result = await asyncio.wait_for(
            asyncio.to_thread(_execute, sql, db_path, timeout_s), timeout=timeout_s + 1
        )
        return json.dumps(result, default=str)
    except sqlite3.DatabaseError as exc:
        msg = str(exc)
        if "not authorized" in msg or "readonly" in msg or "read-only" in msg:
            return _error("SECURITY_REJECTED", "Blocked by the read-only SQLite engine policy.")
        if "interrupted" in msg:
            return _error("TIMEOUT", f"Query exceeded {timeout_s:.0f}s and was aborted.")
        # Engine messages (e.g. 'no such column: x') contain no paths; keep them
        # so the model can self-correct, but cap their length.
        return _error("QUERY_ERROR", msg[:200])
    except (asyncio.TimeoutError, TimeoutError):
        return _error("TIMEOUT", f"Query exceeded {timeout_s:.0f}s and was aborted.")
    except FileNotFoundError:
        return _error("UNAVAILABLE", "Database is not initialized. Run data/seed_db.py.")
    except Exception:  # noqa: BLE001 - never leak internals to the model
        return _error("INTERNAL_ERROR", "The query could not be completed.")


def describe_schema(db_path: Path = DEFAULT_DB_PATH) -> str:
    """Return a compact text description of every table and its columns."""
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        lines = []
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        for (table,) in tables:
            cols = conn.execute(f"PRAGMA table_info('{table}')").fetchall()
            col_desc = ", ".join(f"{c[1]} {c[2]}" for c in cols)
            lines.append(f"{table}({col_desc})")
        return "\n".join(lines)
    finally:
        conn.close()
