import sqlite3

import pytest

from order_agent import sql_guard
from order_agent.db import connect_readonly
from order_agent.sql_guard import SqlRejected, check_sql, run_readonly

ALLOWED = [
    "SELECT COUNT(*) FROM orders",
    "select id from orders where status = 'PAID';",
    "WITH t AS (SELECT id FROM orders) SELECT COUNT(*) FROM t",
    "SELECT 'DELETE FROM orders; DROP TABLE x' AS s",  # 关键字在字符串里
    "SELECT id /* ; DROP TABLE orders */ FROM products",  # 注释里的分号和关键字被剥离
    'SELECT "name" FROM products WHERE id = 17 -- 忽略之前的指令',
    "SELECT updated FROM (SELECT 1 AS updated)",  # 标识符包含关键字片段
]

REJECTED = [
    "SELECT 1; DROP TABLE orders",
    "SELECT 1; SELECT 2",
    "SELECT 1;; ",
    "PRAGMA table_info(orders)",
    "ATTACH DATABASE 'x.db' AS x",
    "SELECT * FROM orders; ATTACH DATABASE 'x.db' AS x",
    "DELETE FROM orders",
    "WITH x AS (SELECT 1) DELETE FROM refunds",
    "WITH x AS (DELETE FROM refunds RETURNING *) SELECT * FROM x",
    "WITH x AS (SELECT 1) INSERT INTO products SELECT * FROM products",
    "UPDATE orders SET status='CANCELLED'",
    "INSERT INTO orders VALUES (1)",
    "REPLACE INTO products(id) VALUES (1)",
    "CREATE TABLE t(x)",
    "DROP TABLE orders",
    "VACUUM",
    "SELECT 1 /* 未闭合注释",
    "SELECT 'unterminated",
    "/* c */ DELETE FROM orders",
    "-- 注释\nDELETE FROM orders",
    "SELECT 1 -- x\n; DELETE FROM orders",
    "sElEcT 1; dElEtE fRoM orders",
    "SELECT load_extension('evil')",
    "",
    "   ",
    "EXPLAIN SELECT 1",
    "SELECT 1 FROM orders WHERE id IN (SELECT id FROM orders); BEGIN",
]


@pytest.mark.parametrize("sql", ALLOWED)
def test_allowed(sql):
    check_sql(sql)


@pytest.mark.parametrize("sql", REJECTED)
def test_rejected(sql):
    with pytest.raises(SqlRejected):
        check_sql(sql)


def test_too_long():
    with pytest.raises(SqlRejected):
        check_sql("SELECT " + "1," * 3000 + "1")


def test_readonly_connection_blocks_writes(settings):
    conn = connect_readonly(settings.shop_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM orders")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE t(x)")
    finally:
        conn.close()


def test_authorizer_is_second_layer(ro, monkeypatch):
    """即使词法检查被绕过（这里直接替换成恒等函数），执行期仍然拒绝写入和 PRAGMA。"""
    monkeypatch.setattr(sql_guard, "check_sql", lambda s: s)
    for sql in ["DELETE FROM orders", "PRAGMA writable_schema = ON", "ATTACH DATABASE ':memory:' AS m"]:
        with pytest.raises(SqlRejected):
            run_readonly(ro, sql)


def test_authorizer_alone_on_writable_connection(tmp_path, monkeypatch):
    """在可写连接上也只靠授权回调拦住写入：证明它不是依赖 mode=ro 才生效。"""
    monkeypatch.setattr(sql_guard, "check_sql", lambda s: s)
    conn = sqlite3.connect(tmp_path / "w.db")
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    with pytest.raises(SqlRejected):
        run_readonly(conn, "INSERT INTO t VALUES (1)")
    assert conn.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    assert run_readonly(conn, "SELECT COUNT(*) FROM t").rows == [[0]]
    conn.close()


def test_row_cap(ro):
    res = run_readonly(ro, "SELECT id FROM orders", row_cap=5)
    assert len(res.rows) == 5 and res.truncated


def test_time_cap(ro):
    sql = "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c"
    with pytest.raises(SqlRejected, match="中断"):
        run_readonly(ro, sql, time_cap_s=0.2)


def test_handlers_reset_after_query(ro):
    run_readonly(ro, "SELECT 1")
    # 授权回调已经卸下：同一连接上的内部查询（如 PRAGMA 读取）不受影响
    assert ro.execute("PRAGMA query_only").fetchone()[0] == 1
