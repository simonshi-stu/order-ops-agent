"""只读 SQL 守卫。

三层防护，任何一层拦住都算拒绝：
1. 词法检查：去掉注释和字符串字面量后，只允许一条以 SELECT / WITH 开头的语句，
   出现任何写入或管理类关键字（INSERT、PRAGMA、ATTACH 等）一律拒绝；
2. SQLite 授权回调：执行期只放行 SELECT / READ / FUNCTION / RECURSIVE，其余动作都 DENY；
3. 连接本身用 mode=ro + PRAGMA query_only 打开。
另有行数上限（多取一行判断是否截断）和执行时间上限（progress handler 中断）。
"""

from __future__ import annotations

import re
import sqlite3
import sys
import time
from dataclasses import dataclass

FORBIDDEN = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "UPSERT",
    "MERGE",
    "CREATE",
    "DROP",
    "ALTER",
    "ATTACH",
    "DETACH",
    "PRAGMA",
    "VACUUM",
    "REINDEX",
    "ANALYZE",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "RELEASE",
    "TRUNCATE",
    "GRANT",
    "LOAD_EXTENSION",
    "RETURNING",
}
FORBIDDEN_FUNCTIONS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}
MAX_SQL_LENGTH = 4000

_SQLITE_RECURSIVE = getattr(sqlite3, "SQLITE_RECURSIVE", 33)
_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, _SQLITE_RECURSIVE}


class SqlRejected(ValueError):
    """SQL 未通过只读检查。"""


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    elapsed_ms: int

    def to_dict(self) -> dict:
        return {
            "columns": self.columns,
            "rows": self.rows,
            "row_count": len(self.rows),
            "truncated": self.truncated,
            "elapsed_ms": self.elapsed_ms,
        }


def _strip(sql: str) -> tuple[str, list[str]]:
    """返回 (去掉注释、字符串内容替换成占位后的 SQL, 词列表)。未闭合的注释/字符串直接拒绝。"""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            out.append(" ")
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                raise SqlRejected("注释未闭合")
            i = j + 2
            out.append(" ")
        elif c in "'\"`[":
            close = "]" if c == "[" else c
            j = i + 1
            while True:
                j = sql.find(close, j)
                if j < 0:
                    raise SqlRejected("字符串或标识符引号未闭合")
                if close != "]" and j + 1 < n and sql[j + 1] == close:
                    j += 2  # 转义的引号 '' 或 ""
                    continue
                break
            # 字符串字面量替换为占位；带引号的标识符保留为一个普通词
            out.append(" 'S' " if c == "'" else " ident ")
            i = j + 1
        else:
            out.append(c)
            i += 1
    cleaned = "".join(out)
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", cleaned.replace("'S'", " "))
    return cleaned, words


def check_sql(sql: str) -> str:
    """通过返回去掉末尾分号的 SQL；不通过抛 SqlRejected。"""
    if not isinstance(sql, str) or not sql.strip():
        raise SqlRejected("SQL 为空")
    if len(sql) > MAX_SQL_LENGTH:
        raise SqlRejected(f"SQL 超过 {MAX_SQL_LENGTH} 字符")
    if "\x00" in sql:
        raise SqlRejected("SQL 含非法字符")
    cleaned, words = _strip(sql)
    body = cleaned.strip()
    if body.endswith(";"):
        body = body[:-1].rstrip()
    if ";" in body:
        raise SqlRejected("只允许一条语句（检测到多个分号分隔的语句）")
    if not words or words[0].upper() not in ("SELECT", "WITH"):
        raise SqlRejected("只允许 SELECT 或 WITH 开头的查询")
    upper = {w.upper() for w in words}
    bad = sorted(upper & FORBIDDEN)
    if bad:
        raise SqlRejected(f"包含不允许的关键字：{', '.join(bad)}")
    bad_fn = sorted({w.lower() for w in words} & FORBIDDEN_FUNCTIONS)
    if bad_fn:
        raise SqlRejected(f"包含不允许的函数：{', '.join(bad_fn)}")
    stripped = sql.strip()
    return stripped[:-1].rstrip() if stripped.endswith(";") else stripped


def _allow_all(*_args):
    return sqlite3.SQLITE_OK


def _authorizer(action, arg1, arg2, dbname, source):
    if action not in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in FORBIDDEN_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def run_readonly(conn: sqlite3.Connection, sql: str, *, row_cap: int = 200, time_cap_s: float = 2.0) -> QueryResult:
    """在已只读打开的连接上执行一条经过检查的查询。"""
    safe_sql = check_sql(sql)
    deadline = time.monotonic() + time_cap_s
    started = time.monotonic()

    def _progress():
        return 1 if time.monotonic() > deadline else 0

    conn.set_authorizer(_authorizer)
    conn.set_progress_handler(_progress, 1000)
    try:
        try:
            cur = conn.execute(safe_sql)
            fetched = cur.fetchmany(row_cap + 1)
        except sqlite3.DatabaseError as exc:
            msg = str(exc)
            if "interrupted" in msg:
                raise SqlRejected(f"查询超过 {time_cap_s} 秒被中断") from exc
            if "not authorized" in msg or "prohibited" in msg:
                raise SqlRejected(f"执行期被授权检查拒绝：{msg}") from exc
            if "readonly" in msg or "read-only" in msg:
                raise SqlRejected(f"只读连接拒绝写入：{msg}") from exc
            raise SqlRejected(f"SQL 执行错误：{msg}") from exc
        except sqlite3.Warning as exc:  # 例如“一次只能执行一条语句”
            raise SqlRejected(f"SQL 被拒绝：{exc}") from exc
        columns = [d[0] for d in (cur.description or [])]
    finally:
        conn.set_progress_handler(None, 0)
        # Python 3.10 不支持 set_authorizer(None)（会变成全部拒绝），用放行回调代替
        conn.set_authorizer(None if sys.version_info >= (3, 11) else _allow_all)
    truncated = len(fetched) > row_cap
    rows = [list(r) for r in fetched[:row_cap]]
    return QueryResult(columns, rows, truncated, int((time.monotonic() - started) * 1000))
