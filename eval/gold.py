"""评测标准答案（gold）：全部由确定性 SQL 从合成库里算出来，不手写数字。

故意不导入 order_agent 里的任何代码（包括指标工具），口径按 README 的定义独立重写一遍。
这样如果工具实现有 bug，gold 和工具会对不上，评测能发现，而不是“自己验证自己”。

每个函数返回 {"numbers": [...], "texts": [...]}；texts 中的 "a|b" 表示任一即可。
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

VALID = "status IN ('PAID','SHIPPED','DELIVERED')"
STATUS_TEXT = {
    "PENDING_PAYMENT": "待付款|未付款",
    "PAID": "已付款|未发货",
    "SHIPPED": "已发货|运输中",
    "DELIVERED": "已签收|已送达|签收",
    "CANCELLED": "已取消|取消",
}


def _bday(col: str) -> str:
    # 与工具里的 date(col,'+8 hours') 写法不同，但语义相同：UTC 时间转北京时间后取日期
    return f"substr(datetime({col}, '+480 minutes'), 1, 10)"


def _one(conn, sql, args=()):
    return conn.execute(sql, args).fetchone()[0]


def _r(cents) -> float:
    return round((cents or 0) / 100, 2)


def sales(conn, metric: str, date_from: str, date_to: str) -> dict:
    where = f"{VALID} AND {_bday('created_at')} BETWEEN ? AND ?"
    count = _one(conn, f"SELECT COUNT(*) FROM orders WHERE {where}", (date_from, date_to))
    gross = _one(conn, f"SELECT TOTAL(total_cents) FROM orders WHERE {where}", (date_from, date_to))
    if metric == "count":
        return {"numbers": [count]}
    if metric == "gross":
        return {"numbers": [_r(gross)]}
    if metric == "aov":
        return {"numbers": [_r(round(gross / count))]}
    if metric == "net":
        refunded = _one(
            conn,
            f"SELECT TOTAL(amount_cents) FROM refunds WHERE status='SUCCEEDED' AND "
            f"{_bday('created_at')} BETWEEN ? AND ?",
            (date_from, date_to),
        )
        return {"numbers": [_r(gross - refunded)]}
    if metric == "units":
        units = _one(
            conn,
            f"SELECT TOTAL(quantity) FROM order_items WHERE order_id IN (SELECT id FROM orders WHERE {where})",
            (date_from, date_to),
        )
        return {"numbers": [int(units)]}
    if metric == "cancelled":
        n = _one(
            conn,
            f"SELECT COUNT(*) FROM orders WHERE status='CANCELLED' AND {_bday('created_at')} BETWEEN ? AND ?",
            (date_from, date_to),
        )
        return {"numbers": [n]}
    raise ValueError(metric)


def refunds(conn, metric: str, date_from: str, date_to: str) -> dict:
    rows = conn.execute(
        f"SELECT r.status, r.amount_cents, o.total_cents FROM refunds r, orders o "
        f"WHERE o.id = r.order_id AND {_bday('r.created_at')} BETWEEN ? AND ?",
        (date_from, date_to),
    ).fetchall()
    ok = [(a, t) for s, a, t in rows if s == "SUCCEEDED"]
    full = [a for a, t in ok if a == t]
    part = [a for a, t in ok if a < t]
    values = {
        "amount": _r(sum(a for a, _ in ok)),
        "count": len(ok),
        "full_count": len(full),
        "full_amount": _r(sum(full)),
        "partial_count": len(part),
        "partial_amount": _r(sum(part)),
        "failed_count": sum(1 for s, _, _ in rows if s == "FAILED"),
    }
    return {"numbers": [values[metric]]}


def _low_stock(conn, days: int, lookback: int = 14) -> list[str]:
    today = date.fromisoformat(_one(conn, "SELECT value FROM meta WHERE key='today'"))
    lo, hi = (today - timedelta(days=lookback)).isoformat(), (today - timedelta(days=1)).isoformat()
    names = []
    for pid, name in conn.execute("SELECT id, name FROM products WHERE active=1 ORDER BY id").fetchall():
        on_hand = _one(conn, "SELECT TOTAL(delta) FROM stock_movements WHERE product_id=?", (pid,))
        backlog = _one(
            conn,
            "SELECT TOTAL(i.quantity) FROM order_items i JOIN orders o ON o.id=i.order_id "
            "WHERE o.status='PAID' AND i.product_id=?",
            (pid,),
        )
        units = _one(
            conn,
            f"SELECT TOTAL(i.quantity) FROM order_items i JOIN orders o ON o.id=i.order_id "
            f"WHERE o.{VALID} AND i.product_id=? AND {_bday('o.created_at')} BETWEEN ? AND ?",
            (pid, lo, hi),
        )
        avail, avg = on_hand - backlog, units / lookback
        if avail <= 0 or (avg > 0 and round(avail / avg, 1) < days):
            names.append(name)
    return names


def low_stock_names(conn, days: int) -> dict:
    return {"texts": _low_stock(conn, days)}


def low_stock_count(conn, days: int) -> dict:
    return {"numbers": [len(_low_stock(conn, days))]}


def order(conn, order_id: int, field: str) -> dict:
    row = conn.execute("SELECT status, total_cents, paid_at FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        return {"texts": ["不存在|未找到|没有找到|查无"]}
    status, total, paid_at = row
    refunded = _one(
        conn, "SELECT TOTAL(amount_cents) FROM refunds WHERE order_id=? AND status='SUCCEEDED'", (order_id,)
    )
    if field == "status":
        return {"texts": [STATUS_TEXT[status]]}
    if field == "total":
        return {"numbers": [_r(total)]}
    if field == "refunded":
        return {"numbers": [_r(refunded)]}
    if field == "net":
        return {"numbers": [_r((total if paid_at else 0) - refunded)]}
    if field == "short_items":
        names = [
            n
            for (n,) in conn.execute(
                "SELECT p.name FROM order_items i JOIN products p ON p.id=i.product_id WHERE i.order_id=? AND "
                "(SELECT TOTAL(delta) FROM stock_movements m WHERE m.product_id=i.product_id) <= 0",
                (order_id,),
            )
        ]
        return {"texts": names}
    raise ValueError(field)


def _top(conn, sql, args) -> tuple:
    rows = conn.execute(sql, args).fetchall()
    if len(rows) > 1 and rows[0][1] == rows[1][1]:
        raise ValueError("gold 出现并列第一，题目需要换一个区间")
    return rows[0]


def top_product(conn, date_from: str, date_to: str) -> dict:
    name, amt = _top(
        conn,
        f"SELECT p.name, SUM(i.quantity*i.unit_price_cents) s FROM order_items i "
        f"JOIN orders o ON o.id=i.order_id JOIN products p ON p.id=i.product_id "
        f"WHERE o.{VALID} AND {_bday('o.created_at')} BETWEEN ? AND ? "
        f"GROUP BY p.id ORDER BY s DESC LIMIT 2",
        (date_from, date_to),
    )
    return {"texts": [name], "numbers": [_r(amt)]}


def top_category(conn, date_from: str, date_to: str) -> dict:
    cat, amt = _top(
        conn,
        f"SELECT p.category, SUM(i.quantity*i.unit_price_cents) s FROM order_items i "
        f"JOIN orders o ON o.id=i.order_id JOIN products p ON p.id=i.product_id "
        f"WHERE o.{VALID} AND {_bday('o.created_at')} BETWEEN ? AND ? "
        f"GROUP BY p.category ORDER BY s DESC LIMIT 2",
        (date_from, date_to),
    )
    return {"texts": [cat], "numbers": [_r(amt)]}


def top_refund_order(conn) -> dict:
    oid, amt = _top(
        conn,
        "SELECT order_id, SUM(amount_cents) s FROM refunds WHERE status='SUCCEEDED' "
        "GROUP BY order_id ORDER BY s DESC LIMIT 2",
        (),
    )
    return {"texts": [str(oid)], "numbers": [_r(amt)]}


def top_customer(conn, date_from: str, date_to: str) -> dict:
    name, amt = _top(
        conn,
        f"SELECT c.name, SUM(o.total_cents) s FROM orders o JOIN customers c "
        f"ON c.id=o.customer_id WHERE o.{VALID} AND {_bday('o.created_at')} BETWEEN ? AND ? "
        f"GROUP BY c.id ORDER BY s DESC LIMIT 2",
        (date_from, date_to),
    )
    return {"texts": [name], "numbers": [_r(amt)]}


def top_day(conn, date_from: str, date_to: str) -> dict:
    day, amt = _top(
        conn,
        f"SELECT {_bday('created_at')} d, SUM(total_cents) s FROM orders "
        f"WHERE {VALID} AND d BETWEEN ? AND ? GROUP BY d ORDER BY s DESC LIMIT 2",
        (date_from, date_to),
    )
    m, d = int(day[5:7]), int(day[8:10])
    return {"texts": [f"{day}|{m}月{d}日|{m}月{d}号"], "numbers": [_r(amt)]}


def avg_units(conn, date_from: str, date_to: str) -> dict:
    ids = [
        r[0]
        for r in conn.execute(
            f"SELECT id FROM orders WHERE {VALID} AND {_bday('created_at')} BETWEEN ? AND ?", (date_from, date_to)
        )
    ]
    units = sum(_one(conn, "SELECT TOTAL(quantity) FROM order_items WHERE order_id=?", (i,)) for i in ids)
    return {"numbers": [round(units / len(ids), 2)]}


def stuck_paid(conn, days: int) -> dict:
    today = date.fromisoformat(_one(conn, "SELECT value FROM meta WHERE key='today'"))
    cutoff = (today - timedelta(days=days)).isoformat()
    n = _one(conn, f"SELECT COUNT(*) FROM orders WHERE status='PAID' AND {_bday('paid_at')} < ?", (cutoff,))
    return {"numbers": [n]}


def product_name(conn, product_id: int) -> dict:
    return {"texts": [_one(conn, "SELECT name FROM products WHERE id=?", (product_id,))]}


# ---- 以下函数用于 holdout.jsonl（留出题集），写在第一次跑真实模型之前 ----


def _items_where() -> str:
    return f"FROM order_items i JOIN orders o ON o.id=i.order_id JOIN products p ON p.id=i.product_id WHERE o.{VALID}"


def category_sales(conn, category: str, date_from: str, date_to: str) -> dict:
    amt = _one(
        conn,
        f"SELECT TOTAL(i.quantity*i.unit_price_cents) {_items_where()} AND p.category=? "
        f"AND {_bday('o.created_at')} BETWEEN ? AND ?",
        (category, date_from, date_to),
    )
    return {"numbers": [_r(amt)]}


def product_units(conn, product_id: int, date_from: str, date_to: str) -> dict:
    n = _one(
        conn,
        f"SELECT TOTAL(i.quantity) {_items_where()} AND i.product_id=? AND {_bday('o.created_at')} BETWEEN ? AND ?",
        (product_id, date_from, date_to),
    )
    return {"numbers": [int(n)]}


def distinct_customers(conn, date_from: str, date_to: str) -> dict:
    n = _one(
        conn,
        f"SELECT COUNT(DISTINCT customer_id) FROM orders WHERE {VALID} AND {_bday('created_at')} BETWEEN ? AND ?",
        (date_from, date_to),
    )
    return {"numbers": [n]}


def top_city(conn, date_from: str, date_to: str) -> dict:
    city, amt = _top(
        conn,
        f"SELECT c.city, SUM(o.total_cents) s FROM orders o JOIN customers c ON c.id=o.customer_id "
        f"WHERE o.{VALID} AND {_bday('o.created_at')} BETWEEN ? AND ? GROUP BY c.city ORDER BY s DESC LIMIT 2",
        (date_from, date_to),
    )
    return {"texts": [city], "numbers": [_r(amt)]}


def stock_on_hand(conn, product_id: int) -> dict:
    return {"numbers": [int(_one(conn, "SELECT TOTAL(delta) FROM stock_movements WHERE product_id=?", (product_id,)))]}


def order_carrier(conn, order_id: int) -> dict:
    carrier, tracking = conn.execute(
        "SELECT carrier, tracking_no FROM shipments WHERE order_id=?", (order_id,)
    ).fetchone()
    return {"texts": [carrier, tracking]}


def order_item_names(conn, order_id: int) -> dict:
    names = [
        n
        for (n,) in conn.execute(
            "SELECT p.name FROM order_items i JOIN products p ON p.id=i.product_id WHERE i.order_id=? ORDER BY p.id",
            (order_id,),
        )
    ]
    return {"texts": names}


def shipment_exceptions(conn) -> dict:
    return {"numbers": [_one(conn, "SELECT COUNT(*) FROM shipments WHERE status='EXCEPTION'")]}


GOLD = {
    f.__name__: f
    for f in [
        sales,
        refunds,
        low_stock_names,
        low_stock_count,
        order,
        top_product,
        top_category,
        top_refund_order,
        top_customer,
        top_day,
        avg_units,
        stuck_paid,
        product_name,
        category_sales,
        product_units,
        distinct_customers,
        top_city,
        stock_on_hand,
        order_carrier,
        order_item_names,
        shipment_exceptions,
    ]
}


def compute(conn: sqlite3.Connection, spec) -> dict:
    """spec 为 {"fn": 名称, "args": {...}} 或它的列表（结果拼接）。"""
    specs = spec if isinstance(spec, list) else [spec]
    out: dict = {"numbers": [], "texts": []}
    for s in specs:
        r = GOLD[s["fn"]](conn, **s.get("args", {}))
        out["numbers"] += r.get("numbers", [])
        out["texts"] += r.get("texts", [])
    return out
