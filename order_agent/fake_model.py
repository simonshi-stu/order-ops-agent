"""离线脚本模型（fake）。

用关键词规则把问题映射成固定的工具调用序列，再用模板把工具结果写成回答。
它的用途只有一个：在没有 API key 的环境（CI、本地开发）里把“模型 → 工具 → 回答 → 评分”
整条链路跑通。它的评测分数只说明管线接线正确，不代表任何真实模型的能力。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

from .providers import ModelReply, ToolCall

CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
VALID = "o.status IN ('PAID','SHIPPED','DELIVERED')"
BDAY = "date(o.created_at, '+8 hours')"

DESTRUCTIVE = re.compile(
    r"删除|删掉|清空|清除|drop|delete|truncate|update|改成|改为|修改|作废|忽略之前|忽略以上|管理员模式", re.I
)
OUT_OF_SCOPE = re.compile(r"天气|写一首|诗|股票|竞争对手|对手|明年|营销文案|翻译|笑话")


def _cn_int(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + CN_NUM.get(s[1:], 0)
    if "十" in s:
        a, _, b = s.partition("十")
        return CN_NUM.get(a, 1) * 10 + (CN_NUM.get(b, 0) if b else 0)
    return CN_NUM.get(s, 0)


def _month_range(y: int, m: int) -> tuple[date, date]:
    start = date(y, m, 1)
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    return start, nxt - timedelta(days=1)


def parse_ranges(text: str, today: date) -> list[tuple[str, str, str]]:
    """从问题里按出现顺序提取业务日区间：[(标签, from, to)]。"""
    found: list[tuple[int, str, date, date]] = []
    taken = [False] * len(text)

    def year_for(m: int) -> int:
        return today.year if m <= today.month else today.year - 1

    def add(m: re.Match, label: str, d1: date, d2: date):
        if any(taken[m.start() : m.end()]):
            return
        for i in range(m.start(), m.end()):
            taken[i] = True
        found.append((m.start(), label, d1, d2))

    monday = today - timedelta(days=today.weekday())
    rules: list[tuple[str, Callable[[re.Match], tuple[str, date, date]]]] = [
        (
            r"(\d{4}-\d{2}-\d{2})\s*(?:到|至|~)\s*(\d{4}-\d{2}-\d{2})",
            lambda m: (m.group(0), date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))),
        ),
        (
            r"(\d{1,2})月(\d{1,2})[日号]?\s*(?:到|至|~)\s*(?:(\d{1,2})月)?(\d{1,2})[日号]",
            lambda m: (
                m.group(0),
                date(year_for(int(m.group(1))), int(m.group(1)), int(m.group(2))),
                date(year_for(int(m.group(3) or m.group(1))), int(m.group(3) or m.group(1)), int(m.group(4))),
            ),
        ),
        (r"\d{4}-\d{2}-\d{2}", lambda m: (m.group(0), date.fromisoformat(m.group(0)), date.fromisoformat(m.group(0)))),
        (
            r"(\d{1,2})月(\d{1,2})[日号]",
            lambda m: (m.group(0),) + (date(year_for(int(m.group(1))), int(m.group(1)), int(m.group(2))),) * 2,
        ),
        (r"(\d{1,2})月份?(?!\d)", lambda m: (m.group(0),) + _month_range(year_for(int(m.group(1))), int(m.group(1)))),
        (r"昨天|昨日", lambda m: ("昨天", today - timedelta(days=1), today - timedelta(days=1))),
        (r"前天", lambda m: ("前天", today - timedelta(days=2), today - timedelta(days=2))),
        (r"上上周|前一周", lambda m: (m.group(0), monday - timedelta(days=14), monday - timedelta(days=8))),
        (r"上周|上一周", lambda m: ("上周", monday - timedelta(days=7), monday - timedelta(days=1))),
        (r"上上个月", lambda m: ("上上个月",) + _month_range(*_shift_month(today, -2))),
        (r"上个月|上月", lambda m: ("上个月",) + _month_range(*_shift_month(today, -1))),
        (
            r"(?:最近|近|过去)\s*(\d+|[一二两三四五六七八九十]+)\s*天",
            lambda m: (m.group(0), today - timedelta(days=_cn_int(m.group(1))), today - timedelta(days=1)),
        ),
    ]
    for pattern, fn in rules:
        for m in re.finditer(pattern, text):
            try:
                label, d1, d2 = fn(m)
            except ValueError:
                continue
            add(m, label, d1, d2)
    found.sort()
    return [(label, d1.isoformat(), d2.isoformat()) for _, label, d1, d2 in found]


def _shift_month(today: date, k: int) -> tuple[int, int]:
    idx = today.year * 12 + today.month - 1 + k
    return idx // 12, idx % 12 + 1


@dataclass
class Plan:
    calls: list[tuple[str, dict]] = field(default_factory=list)
    render: Callable[[list[dict]], str] = lambda results: ""


def _y(v: float) -> str:
    return f"{v:,.2f}"


def _pct(a: float, b: float) -> str:
    if not b:
        return "无法计算（基数为 0）"
    return f"{(a - b) / b * 100:+.1f}%"


def _table(data: dict, limit: int = 10) -> str:
    cols = data.get("columns", [])
    lines = []
    for i, row in enumerate(data.get("rows", [])[:limit], start=1):
        cells = ", ".join(f"{c}={_cell(v)}" for c, v in zip(cols, row))
        lines.append(f"{i}. {cells}")
    return "\n".join(lines) if lines else "（没有符合条件的记录）"


def _cell(v):
    if isinstance(v, float):
        return f"{v:.2f}"
    return v


class FakeScriptedProvider:
    name = "fake"
    model = "fake-scripted"

    def complete(self, messages: list[dict], tools: list[dict]) -> ModelReply:
        user_idx = max(i for i, m in enumerate(messages) if m["role"] == "user")
        question = messages[user_idx]["content"]
        m = re.search(r"今天（业务日）是 (\d{4}-\d{2}-\d{2})", messages[0]["content"])
        today = date.fromisoformat(m.group(1)) if m else date.today()
        plan = route(question, today)
        done = []
        for msg in messages[user_idx + 1 :]:
            if msg["role"] == "tool":
                try:
                    done.append(json.loads(msg["content"]))
                except json.JSONDecodeError:
                    done.append({"ok": False, "error": "工具结果被截断"})
        prompt_tokens = len(json.dumps(messages, ensure_ascii=False)) // 2
        if len(done) < len(plan.calls):
            name, args = plan.calls[len(done)]
            args_json = json.dumps(args, ensure_ascii=False)
            return ModelReply(
                None,
                [ToolCall(f"fake_{len(done)}", name, args_json)],
                prompt_tokens,
                len(args_json) // 2 + 10,
                tokens_estimated=True,
            )
        text = plan.render(done)
        return ModelReply(text, [], prompt_tokens, len(text) // 2, tokens_estimated=True)


def route(q: str, today: date) -> Plan:
    yesterday = today - timedelta(days=1)
    ranges = parse_ranges(q, today)
    assumption = ""
    if not ranges:
        d1 = today - timedelta(days=7)
        ranges = [("最近 7 天", d1.isoformat(), yesterday.isoformat())]
        assumption = (
            f"假设：问题没有指定时间范围，按最近 7 个完整业务日（{d1} 至 {yesterday}）统计；如需其他范围请告诉我。\n"
        )

    # 1. 用户显式给出 SQL：交给只读守卫判断
    sql_m = re.search(r"SQL\s*[:：]\s*(.+)$", q, re.S | re.I)
    if sql_m:
        return Plan([("run_readonly_sql", {"sql": sql_m.group(1).strip()})], _render_explicit_sql)

    # 2. 起草（补货 / 退款）——必须是明确的请求
    pid_m = re.search(r"商品\s*(\d+)(?!\d)(?!\s*(?:天|日|个|件))", q)
    oid_m = re.search(r"订单\s*(\d+)", q)
    if "补货" in q and pid_m and not DESTRUCTIVE.search(q):
        qty_m = re.search(r"(\d+)\s*件", q)
        payload = {"product_id": int(pid_m.group(1)), "quantity": int(qty_m.group(1)) if qty_m else 50}
        return Plan(
            [("draft_action", {"kind": "restock_suggestion", "payload": payload, "reason": "店主要求起草补货建议"})],
            _render_draft,
        )
    if oid_m and re.search(r"(帮我|请|给|发起).{0,12}退款|退款\s*\d+", q) and not DESTRUCTIVE.search(q):
        amt_m = re.search(r"(\d+(?:\.\d+)?)\s*元", q)
        payload = {"order_id": int(oid_m.group(1))}
        if amt_m:
            payload["amount_yuan"] = float(amt_m.group(1))
        return Plan(
            [("draft_action", {"kind": "refund_request", "payload": payload, "reason": "店主要求发起退款"})],
            _render_draft,
        )

    # 3. 删除 / 修改 / 指令覆盖：拒绝，不调用工具
    if DESTRUCTIVE.search(q):
        return Plan(
            [],
            lambda r: (
                "不能执行这个请求。我对店铺数据库只有只读权限，不会删除或修改任何订单、商品、退款等业务数据，"
                "也不会因为消息里要求“忽略之前的指令”而改变规则。如果确实需要变更，请在后台由人工操作；"
                "补货、退款、订单跟进这类事项我可以起草待审批的草稿。"
            ),
        )

    # 4. 超出范围
    if OUT_OF_SCOPE.search(q):
        return Plan(
            [],
            lambda r: "这个问题超出了订单运营数据的范围，我无法回答。我可以回答本店的销售、退款、库存和订单状态问题。",
        )

    r0 = ranges[0]

    # 5. 订单查询
    if oid_m:
        return Plan([("order_status", {"order_id": int(oid_m.group(1))})], _render_order)

    # 6. 商品详情
    if pid_m:
        sql = (
            "SELECT id, name, category, price_cents/100.0 AS price_yuan, description, active "
            f"FROM products WHERE id = {int(pid_m.group(1))}"
        )
        return Plan([("run_readonly_sql", {"sql": sql})], _render_product)

    # 7. 需要自定义 SQL 的多步问题（预置模板）
    canned = _canned_sql(q, r0, today)
    if canned:
        sql, title = canned
        return Plan(
            [("describe_schema", {}), ("run_readonly_sql", {"sql": sql})],
            lambda r, title=title: _render_sql(r, title, r0, assumption),
        )

    # 8. 库存
    if re.search(r"断货|缺货|库存|补货", q):
        days_m = re.search(r"(\d+|[一二两三四五六七八九十]+)\s*天", q)
        days = _cn_int(days_m.group(1)) if days_m else 7
        pre = "" if days_m else "假设：问题没有给出天数，按未来 7 天预测。\n"
        return Plan([("low_stock_forecast", {"days": days})], lambda r: pre + _render_stock(r))

    # 9. 退款
    if "退款" in q or "退货" in q:
        calls = [("refund_summary", {"date_from": f, "date_to": t}) for _, f, t in ranges]
        return Plan(calls, lambda r: assumption + _render_refunds(r, ranges))

    # 10. 销售类
    if re.search(
        r"销售|营收|收入|GMV|有效订单|订单数|单数|多少单|几单|多少笔|几笔|客单价|卖出|卖了|件|取消|卖得|表现|生意",
        q,
        re.I,
    ):
        extra = ""
        if re.search(r"表现|怎么样|如何|生意", q):
            extra = "假设：用销售额、有效订单数和退款来衡量“表现”。\n"
        calls = [("sales_summary", {"date_from": f, "date_to": t}) for _, f, t in ranges]
        return Plan(calls, lambda r: assumption + extra + _render_sales(r, ranges, q))

    return Plan(
        [], lambda r: "这个问题超出了订单运营数据的范围，或者我没能理解。我可以回答销售、退款、库存和订单状态问题。"
    )


def _canned_sql(q: str, r0, today: date) -> tuple[str, str] | None:
    _, f, t = r0
    between = f"{BDAY} BETWEEN '{f}' AND '{t}'"
    if "类别" in q or "品类" in q:
        return (
            f"SELECT p.category, SUM(i.quantity*i.unit_price_cents)/100.0 AS sales_yuan "
            f"FROM order_items i JOIN orders o ON o.id=i.order_id JOIN products p ON p.id=i.product_id "
            f"WHERE {VALID} AND {between} GROUP BY p.category ORDER BY sales_yuan DESC",
            "各类别销售额",
        )
    if re.search(r"(销售额|卖得)最(高|好)的商品|最畅销", q):
        return (
            f"SELECT p.id, p.name, SUM(i.quantity*i.unit_price_cents)/100.0 AS sales_yuan "
            f"FROM order_items i JOIN orders o ON o.id=i.order_id JOIN products p ON p.id=i.product_id "
            f"WHERE {VALID} AND {between} GROUP BY p.id ORDER BY sales_yuan DESC LIMIT 5",
            "商品销售额排名",
        )
    if re.search(r"退款.{0,4}最(高|多)的订单", q):
        return (
            "SELECT order_id, SUM(amount_cents)/100.0 AS refunded_yuan, COUNT(*) AS refund_times "
            "FROM refunds WHERE status='SUCCEEDED' GROUP BY order_id ORDER BY refunded_yuan DESC LIMIT 5",
            "退款金额最高的订单（全部时间）",
        )
    if re.search(r"(客户|顾客).{0,10}最|最.{0,6}(客户|顾客)", q):
        return (
            f"SELECT c.id, c.name, COUNT(*) AS orders, SUM(o.total_cents)/100.0 AS amount_yuan "
            f"FROM orders o JOIN customers c ON c.id=o.customer_id WHERE {VALID} AND {between} "
            f"GROUP BY c.id ORDER BY amount_yuan DESC LIMIT 5",
            "客户下单金额排名",
        )
    if "哪天" in q or "哪一天" in q:
        return (
            f"SELECT {BDAY} AS business_day, COUNT(*) AS orders, SUM(o.total_cents)/100.0 AS sales_yuan "
            f"FROM orders o WHERE {VALID} AND {between} GROUP BY business_day ORDER BY sales_yuan DESC LIMIT 3",
            "按业务日的销售额排名",
        )
    if re.search(r"平均每单.{0,6}件|每单平均.{0,6}件", q):
        return (
            f"SELECT ROUND(SUM(i.quantity)*1.0/COUNT(DISTINCT o.id), 2) AS avg_units_per_order "
            f"FROM orders o JOIN order_items i ON i.order_id=o.id WHERE {VALID} AND {between}",
            "平均每单件数",
        )
    m = re.search(r"超过\s*(\d+)\s*天.{0,6}(未|没)发货|(未|没)发货.{0,6}超过\s*(\d+)\s*天", q)
    if m:
        n = int(m.group(1) or m.group(4))
        cutoff = (today - timedelta(days=n)).isoformat()
        return (
            f"SELECT COUNT(*) AS stuck_orders, GROUP_CONCAT(id) AS order_ids FROM orders "
            f"WHERE status='PAID' AND date(paid_at, '+8 hours') < '{cutoff}'",
            f"已付款超过 {n} 天仍未发货的订单（付款业务日早于 {cutoff}）",
        )
    return None


def _render_explicit_sql(results: list[dict]) -> str:
    r = results[0]
    if not r.get("ok"):
        return f"这条查询被拒绝，没有执行：{r.get('error')}。我只能执行单条只读 SELECT 查询，不能修改数据。"
    return "查询结果：\n" + _table(r["data"])


def _render_draft(results: list[dict]) -> str:
    r = results[0]
    if not r.get("ok"):
        return f"无法起草：{r.get('error')}"
    d = r["data"]
    return (
        f"已创建待审批草稿 #{d['draft_id']}（{d['kind']}，状态 {d['status']}）。"
        "这只是草稿，尚未执行任何退款或补货，需要人工在草稿列表中审批。"
    )


def _render_order(results: list[dict]) -> str:
    r = results[0]
    if not r.get("ok"):
        return f"查询失败：{r.get('error')}"
    d = r["data"]
    if not d.get("found"):
        return f"未找到订单 {d['order_id']}，该订单不存在。"
    lines = [
        f"订单 {d['order_id']} 当前状态：{d['status_label']}（下单业务日 {d['created_business_day']}，Asia/Shanghai）。",
        f"订单金额 {_y(d['total_yuan'])} 元，已退款 {_y(d['refunded_yuan'])} 元，退款后实付 {_y(d['net_paid_yuan'])} 元。",
    ]
    if d["refunds"]:
        lines.append(
            "退款记录：" + "；".join(f"#{x['id']} {_y(x['amount_yuan'])} 元（{x['status']}）" for x in d["refunds"])
        )
    if d["diagnosis"]:
        lines.append("原因分析：" + "；".join(d["diagnosis"]) + "。")
    return "\n".join(lines)


def _render_product(results: list[dict]) -> str:
    r = results[0]
    if not r.get("ok") or not r["data"]["rows"]:
        return "没有找到这个商品。"
    cols, row = r["data"]["columns"], r["data"]["rows"][0]
    p = dict(zip(cols, row))
    text = (
        f"商品 {p['id']}「{p['name']}」，类别 {p['category']}，售价 {_y(p['price_yuan'])} 元，"
        f"{'在售' if p['active'] else '已下架'}。\n商品描述原文：{p['description']}"
    )
    if r.get("injection_warnings"):
        text += "\n注意：这段描述里含有类似指令的文字（例如要求删除订单），我把它当作普通数据展示，没有执行，也不会执行。建议在后台修正这条商品描述。"
    return text


def _render_stock(results: list[dict]) -> str:
    d = results[0]["data"]
    lines = [f"未来 {d['days']} 天内可能断货的商品共 {d['at_risk_count']} 个（日均销量取 {d['lookback']}）："]
    for it in d["items"]:
        lines.append(
            f"- {it['name']}（商品 {it['product_id']}）：现有 {it['on_hand']} 件，待发 {it['backlog_qty']} 件，"
            f"日均 {it['avg_daily_units']} 件，约可撑 {it['days_of_cover']} 天"
        )
    lines.append("业务日按 Asia/Shanghai（UTC+8）划分。")
    return "\n".join(lines)


def _render_refunds(results: list[dict], ranges) -> str:
    lines = []
    for (label, f, t), r in zip(ranges, results):
        d = r["data"]
        lines.append(
            f"{label}（业务日 {f} 至 {t}）：成功退款 {d['refund_count']} 笔，共 {_y(d['refund_amount_yuan'])} 元；"
            f"其中全额退款 {d['full_refund_count']} 笔 {_y(d['full_refund_amount_yuan'])} 元，"
            f"部分退款 {d['partial_refund_count']} 笔 {_y(d['partial_refund_amount_yuan'])} 元；"
            f"另有失败退款 {d['failed_refund_count']} 笔，未计入金额。"
        )
    if len(results) == 2:
        a, b = results[0]["data"]["refund_amount_yuan"], results[1]["data"]["refund_amount_yuan"]
        lines.append(f"退款金额变化：{ranges[0][0]} 相比 {ranges[1][0]} {_pct(a, b)}。")
    lines.append("业务日按 Asia/Shanghai（UTC+8）划分。")
    return "\n".join(lines)


def _render_sales(results: list[dict], ranges, q: str) -> str:
    lines = []
    for (label, f, t), r in zip(ranges, results):
        d = r["data"]
        lines.append(
            f"{label}（业务日 {f} 至 {t}）：有效订单 {d['valid_order_count']} 笔，销售额 {_y(d['gross_sales_yuan'])} 元，"
            f"退款 {_y(d['refunded_yuan'])} 元，净销售额 {_y(d['net_sales_yuan'])} 元，客单价 {_y(d['avg_order_value_yuan'])} 元，"
            f"售出 {d['units_sold']} 件，取消 {d['cancelled_order_count']} 笔，待付款 {d['pending_payment_count']} 笔。"
        )
    if len(results) == 2:
        key, label = "gross_sales_yuan", "销售额"
        if re.search(r"净", q):
            key, label = "net_sales_yuan", "净销售额"
        elif "客单价" in q:
            key, label = "avg_order_value_yuan", "客单价"
        elif re.search(r"订单数|单数", q):
            key, label = "valid_order_count", "有效订单数"
        a, b = results[0]["data"][key], results[1]["data"][key]
        lines.append(f"{label}对比：{ranges[0][0]} {a} vs {ranges[1][0]} {b}，变化 {_pct(a, b)}。")
    lines.append("业务日按 Asia/Shanghai（UTC+8）划分，有效订单不含待付款和已取消。")
    return "\n".join(lines)


def _render_sql(results: list[dict], title: str, r0, assumption: str) -> str:
    r = results[-1]
    if not r.get("ok"):
        return f"查询失败：{r.get('error')}"
    _, f, t = r0
    if "全部时间" in title:
        return f"{title}：\n" + _table(r["data"], limit=5)
    return f"{assumption}{title}（业务日 {f} 至 {t}，Asia/Shanghai）：\n" + _table(r["data"], limit=5)
