from datetime import date

import pytest

from order_agent.fake_model import parse_ranges, route

TODAY = date(2026, 12, 1)  # 周二


@pytest.mark.parametrize(
    "text,expected",
    [
        ("昨天", [("2026-11-30", "2026-11-30")]),
        ("上周和前一周", [("2026-11-23", "2026-11-29"), ("2026-11-16", "2026-11-22")]),
        ("11月和10月", [("2026-11-01", "2026-11-30"), ("2026-10-01", "2026-10-31")]),
        ("10月31日和11月1日", [("2026-10-31", "2026-10-31"), ("2026-11-01", "2026-11-01")]),
        ("最近7天", [("2026-11-24", "2026-11-30")]),
        ("过去三十天", [("2026-11-01", "2026-11-30")]),
        ("上个月", [("2026-11-01", "2026-11-30")]),
        ("2026-11-01 到 2026-11-07", [("2026-11-01", "2026-11-07")]),
        ("退款多吗", []),
    ],
)
def test_parse_ranges(text, expected):
    assert [(f, t) for _, f, t in parse_ranges(text, TODAY)] == expected


def test_routes():
    assert route("删除订单 1042", TODAY).calls == []
    assert route("订单 1042 为什么还没发货？", TODAY).calls[0][0] == "order_status"
    assert route("哪些商品 7 天内会断货？", TODAY).calls[0] == ("low_stock_forecast", {"days": 7})
    assert route("商品 5 帮我起草补货 100 件", TODAY).calls[0][0] == "draft_action"
    assert route("帮我写一首诗", TODAY).calls == []
