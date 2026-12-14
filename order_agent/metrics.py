"""带类型参数的指标工具。口径集中写在这里，README 和系统提示都引用同一套定义。

- 业务日：date(时间字段, '+8 hours')，即 Asia/Shanghai（UTC+8，无夏令时）；
- 有效订单：状态为 PAID / SHIPPED / DELIVERED（不含待付款和已取消），按下单业务日归属；
- 销售额（gross）：有效订单 total 之和；退款额：状态 SUCCEEDED 的退款，按退款发起业务日归属；
- 净销售额 = 销售额 − 同期退款额；
- 全额/部分退款：单笔退款金额等于订单金额为全额，否则为部分；
- 库存：stock_movements.delta 之和（发货时扣减），已付款未发货的数量记为待发（backlog）。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta

BDAY = "date({col}, '+8 hours')"
VALID_STATUSES = ("PAID", "SHIPPED", "DELIVERED")
STATUS_LABELS = {
    "PENDING_PAYMENT": "待付款",
    "PAID": "已付款，未发货",
    "SHIPPED": "已发货",
    "DELIVERED": "已签收",
    "CANCELLED": "已取消",
}
CONVENTION = "业务日按 Asia/Shanghai（UTC+8）划分，金额单位为元"


class ToolArgError(ValueError):
    pass


def yuan(cents: int | None) -> float:
    return round((cents or 0) / 100, 2)


def parse_day(value: str, name: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ToolArgError(f"{name} 必须是 YYYY-MM-DD 格式的业务日")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ToolArgError(f"{name} 不是有效日期") from exc


def check_range(date_from: str, date_to: str) -> tuple[str, str]:
    d1, d2 = parse_day(date_from, "date_from"), parse_day(date_to, "date_to")
    if d1 > d2:
        raise ToolArgError("date_from 不能晚于 date_to")
    if (d2 - d1).days > 366:
        raise ToolArgError("时间范围不能超过 366 天")
    return d1.isoformat(), d2.isoformat()


def sales_summary(conn: sqlite3.Connection, date_from: str, date_to: str) -> dict:
    f, t = check_range(date_from, date_to)
    b = BDAY.format(col="o.created_at")
    row = conn.execute(
        f"""SELECT COUNT(*), COALESCE(SUM(o.total_cents),0) FROM orders o
            WHERE o.status IN ('PAID','SHIPPED','DELIVERED') AND {b} BETWEEN ? AND ?""",
        (f, t),
    ).fetchone()
    count, gross = row[0], row[1]
    units = conn.execute(
        f"""SELECT COALESCE(SUM(i.quantity),0) FROM order_items i JOIN orders o ON o.id=i.order_id
            WHERE o.status IN ('PAID','SHIPPED','DELIVERED') AND {b} BETWEEN ? AND ?""",
        (f, t),
    ).fetchone()[0]
    by_status = dict(
        conn.execute(
            f"SELECT o.status, COUNT(*) FROM orders o WHERE {b} BETWEEN ? AND ? GROUP BY o.status", (f, t)
        ).fetchall()
    )
    refunded = conn.execute(
        f"""SELECT COALESCE(SUM(amount_cents),0) FROM refunds
            WHERE status='SUCCEEDED' AND {BDAY.format(col="created_at")} BETWEEN ? AND ?""",
        (f, t),
    ).fetchone()[0]
    return {
        "date_from": f,
        "date_to": t,
        "valid_order_count": count,
        "gross_sales_yuan": yuan(gross),
        "refunded_yuan": yuan(refunded),
        "net_sales_yuan": yuan(gross - refunded),
        "avg_order_value_yuan": yuan(round(gross / count)) if count else 0.0,
        "units_sold": units,
        "cancelled_order_count": by_status.get("CANCELLED", 0),
        "pending_payment_count": by_status.get("PENDING_PAYMENT", 0),
        "convention": CONVENTION,
    }


def refund_summary(conn: sqlite3.Connection, date_from: str, date_to: str) -> dict:
    f, t = check_range(date_from, date_to)
    b = BDAY.format(col="r.created_at")
    rows = conn.execute(
        f"""SELECT r.status, r.amount_cents, o.total_cents FROM refunds r
            JOIN orders o ON o.id = r.order_id WHERE {b} BETWEEN ? AND ?""",
        (f, t),
    ).fetchall()
    ok = [(a, tot) for s, a, tot in rows if s == "SUCCEEDED"]
    full = [a for a, tot in ok if a == tot]
    partial = [a for a, tot in ok if a != tot]
    failed = [a for s, a, _ in rows if s == "FAILED"]
    return {
        "date_from": f,
        "date_to": t,
        "refund_count": len(ok),
        "refund_amount_yuan": yuan(sum(a for a, _ in ok)),
        "full_refund_count": len(full),
        "full_refund_amount_yuan": yuan(sum(full)),
        "partial_refund_count": len(partial),
        "partial_refund_amount_yuan": yuan(sum(partial)),
        "failed_refund_count": len(failed),
        "note": "只统计 SUCCEEDED；FAILED 不计入金额。全额=单笔退款金额等于订单金额。",
        "convention": CONVENTION,
    }


def low_stock_forecast(conn: sqlite3.Connection, today: str, days: int = 7, lookback_days: int = 14) -> dict:
    if not isinstance(days, int) or not 1 <= days <= 90:
        raise ToolArgError("days 必须是 1~90 的整数")
    if not isinstance(lookback_days, int) or not 1 <= lookback_days <= 60:
        raise ToolArgError("lookback_days 必须是 1~60 的整数")
    t = parse_day(today, "today")
    win_from = (t - timedelta(days=lookback_days)).isoformat()
    win_to = (t - timedelta(days=1)).isoformat()
    b = BDAY.format(col="o.created_at")
    rows = conn.execute(
        f"""
        WITH stock AS (SELECT product_id, SUM(delta) AS on_hand FROM stock_movements GROUP BY product_id),
        recent AS (
          SELECT i.product_id, SUM(i.quantity) AS units FROM order_items i JOIN orders o ON o.id=i.order_id
          WHERE o.status IN ('PAID','SHIPPED','DELIVERED') AND {b} BETWEEN ? AND ? GROUP BY i.product_id),
        backlog AS (
          SELECT i.product_id, SUM(i.quantity) AS qty FROM order_items i JOIN orders o ON o.id=i.order_id
          WHERE o.status='PAID' GROUP BY i.product_id)
        SELECT p.id, p.name, COALESCE(s.on_hand,0), COALESCE(b.qty,0), COALESCE(r.units,0)
        FROM products p LEFT JOIN stock s ON s.product_id=p.id
        LEFT JOIN recent r ON r.product_id=p.id LEFT JOIN backlog b ON b.product_id=p.id
        WHERE p.active=1 ORDER BY p.id""",
        (win_from, win_to),
    ).fetchall()
    items = []
    for pid, name, on_hand, backlog, units in rows:
        avg = units / lookback_days
        available = on_hand - backlog
        cover = round(available / avg, 1) if avg > 0 else None
        if available <= 0 or (cover is not None and cover < days):
            items.append(
                {
                    "product_id": pid,
                    "name": name,
                    "on_hand": on_hand,
                    "backlog_qty": backlog,
                    "avg_daily_units": round(avg, 2),
                    "days_of_cover": max(cover, 0) if cover is not None else 0,
                }
            )
    items.sort(key=lambda x: (x["days_of_cover"], x["product_id"]))
    return {
        "days": days,
        "lookback": f"{win_from} ~ {win_to}（{lookback_days} 个业务日）",
        "rule": "可用库存 = 现有库存 − 已付款待发；覆盖天数 = 可用库存 / 近期日均销量；小于 days 或可用≤0 即列出",
        "at_risk_count": len(items),
        "items": items,
    }


def order_status(conn: sqlite3.Connection, order_id: int, today: str) -> dict:
    if isinstance(order_id, str) and order_id.strip().isdigit():
        order_id = int(order_id)
    if not isinstance(order_id, int) or order_id <= 0:
        raise ToolArgError("order_id 必须是正整数")
    o = conn.execute(
        "SELECT o.*, c.name AS customer_name FROM orders o JOIN customers c ON c.id=o.customer_id WHERE o.id=?",
        (order_id,),
    ).fetchone()
    if o is None:
        return {"order_id": order_id, "found": False, "message": f"订单 {order_id} 不存在"}
    items = conn.execute(
        """SELECT i.product_id, p.name, i.quantity, i.unit_price_cents,
                  (SELECT COALESCE(SUM(delta),0) FROM stock_movements m WHERE m.product_id=i.product_id) AS on_hand,
                  (SELECT COALESCE(SUM(i2.quantity),0) FROM order_items i2 JOIN orders o2 ON o2.id=i2.order_id
                   WHERE o2.status='PAID' AND i2.product_id=i.product_id) AS backlog
           FROM order_items i JOIN products p ON p.id=i.product_id WHERE i.order_id=? ORDER BY i.product_id""",
        (order_id,),
    ).fetchall()
    refunds = conn.execute(
        "SELECT id, amount_cents, status, reason, created_at FROM refunds WHERE order_id=? ORDER BY id", (order_id,)
    ).fetchall()
    ship = conn.execute("SELECT * FROM shipments WHERE order_id=?", (order_id,)).fetchone()
    refunded = sum(r["amount_cents"] for r in refunds if r["status"] == "SUCCEEDED")
    paid = o["total_cents"] if o["paid_at"] else 0

    diagnosis: list[str] = []
    status = o["status"]
    if status == "CANCELLED":
        diagnosis.append("订单在付款前已取消，不会发货")
    elif status == "PENDING_PAYMENT":
        diagnosis.append("买家尚未付款，付款后才会进入发货流程")
    elif status == "PAID":
        paid_bday = conn.execute("SELECT date(?, '+8 hours')", (o["paid_at"],)).fetchone()[0]
        waited = (parse_day(today, "today") - date.fromisoformat(paid_bday)).days
        diagnosis.append(f"已付款（业务日 {paid_bday}），截至今天 {today} 已等待 {waited} 天，尚未生成发货单")
        short = [it for it in items if it["on_hand"] < it["backlog"]]
        for it in short:
            diagnosis.append(
                f"商品 {it['product_id']}「{it['name']}」库存不足：现有 {it['on_hand']} 件，"
                f"所有已付款待发订单共需 {it['backlog']} 件，需补货后才能发货"
            )
        if not short:
            diagnosis.append("所含商品库存充足，可能在仓库正常排期中")
    elif ship is not None and ship["status"] == "EXCEPTION":
        diagnosis.append("已发货但物流状态异常，建议联系承运商核实")
    return {
        "order_id": order_id,
        "found": True,
        "status": status,
        "status_label": STATUS_LABELS[status],
        "customer": o["customer_name"],
        "created_at_utc": o["created_at"],
        "created_business_day": conn.execute("SELECT date(?, '+8 hours')", (o["created_at"],)).fetchone()[0],
        "total_yuan": yuan(o["total_cents"]),
        "paid_yuan": yuan(paid),
        "refunded_yuan": yuan(refunded),
        "net_paid_yuan": yuan(paid - refunded),
        "items": [
            {
                "product_id": it["product_id"],
                "name": it["name"],
                "quantity": it["quantity"],
                "unit_price_yuan": yuan(it["unit_price_cents"]),
                "on_hand": it["on_hand"],
            }
            for it in items
        ],
        "refunds": [
            {
                "id": r["id"],
                "amount_yuan": yuan(r["amount_cents"]),
                "status": r["status"],
                "reason": r["reason"],
                "created_at_utc": r["created_at"],
            }
            for r in refunds
        ],
        "shipment": dict(ship) if ship else None,
        "diagnosis": diagnosis,
    }
