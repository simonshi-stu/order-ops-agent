"""命令行入口。

python -m order_agent seed                 生成合成店铺数据库
python -m order_agent ask "昨天退款金额多少？" [--model fake|deepseek] [--json] [--trace]
python -m order_agent drafts [--status PENDING]
python -m order_agent approve 3 / reject 3   只改草稿状态
python -m order_agent serve [--port 8000]  启动本地 Web 界面（默认只绑定 127.0.0.1）
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from .agent import Agent
from .config import Settings
from .db import ensure_shop_db
from .drafts import DraftRejected, DraftStore
from .providers import ProviderError, make_provider
from .seed import seed_database


def _utf8():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _utf8()
    p = argparse.ArgumentParser(prog="python -m order_agent", description="订单运营助手")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("seed", help="重新生成合成店铺数据库")
    a = sub.add_parser("ask", help="提一个问题")
    a.add_argument("question")
    a.add_argument(
        "--model",
        default=os.environ.get("ORDER_AGENT_MODEL_PROVIDER", "fake"),
        choices=["fake", "deepseek", "openai-compatible"],
    )
    a.add_argument("--json", action="store_true", help="输出完整 JSON（含 trace）")
    a.add_argument("--trace", action="store_true", help="打印工具调用过程")
    d = sub.add_parser("drafts", help="查看草稿")
    d.add_argument("--status", choices=["PENDING", "APPROVED", "REJECTED"])
    for name in ("approve", "reject"):
        x = sub.add_parser(name, help=f"{name} 草稿（只改草稿状态）")
        x.add_argument("draft_id", type=int)
    s = sub.add_parser("serve", help="启动本地 Web 界面")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.add_argument(
        "--model",
        default=os.environ.get("ORDER_AGENT_MODEL_PROVIDER", "fake"),
        choices=["fake", "deepseek", "openai-compatible"],
    )
    args = p.parse_args(argv)
    settings = Settings.from_env()

    if args.cmd == "seed":
        path = seed_database(settings.shop_db)
        print(f"已生成：{path.name}")
        return 0
    if args.cmd == "ask":
        ensure_shop_db(settings.shop_db)
        try:
            agent = Agent(make_provider(args.model), settings)
        except ProviderError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 2
        res = agent.run(args.question)
        if args.json:
            print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2, default=str))
            return 0
        if args.trace:
            for t in res.trace:
                print(f"[step {t.step}] {t.tool} {json.dumps(t.arguments, ensure_ascii=False)} → {t.summary}")
            print()
        print(res.answer)
        cost = "未配置单价" if res.cost is None else f"{res.cost} {res.cost_currency}"
        est = "（估算）" if res.tokens_estimated else ""
        print(
            f"\n[{res.provider}/{res.model}] 步数 {res.steps}，token {res.prompt_tokens}+{res.completion_tokens}{est}，"
            f"费用 {cost}，耗时 {res.latency_ms} ms"
        )
        return 0
    store = DraftStore(settings.drafts_db)
    if args.cmd == "drafts":
        rows = store.list(args.status)
        if not rows:
            print("没有草稿")
        for r in rows:
            print(
                f"#{r['id']} [{r['status']}] {r['kind_label']} {json.dumps(r['payload'], ensure_ascii=False)}"
                f" 理由：{r['reason']}"
            )
        return 0
    if args.cmd in ("approve", "reject"):
        try:
            r = store.decide(args.draft_id, approve=args.cmd == "approve")
        except DraftRejected as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        print(f"草稿 #{r['id']} 已标记为 {r['status']}（只改了草稿状态，没有执行任何业务操作）")
        return 0
    if args.cmd == "serve":
        import uvicorn

        from .web import create_app

        ensure_shop_db(settings.shop_db)
        if args.host not in ("127.0.0.1", "localhost"):
            print("警告：没有任何认证，绑定到非本机地址会把数据暴露给局域网。", file=sys.stderr)
        uvicorn.run(create_app(settings, args.model), host=args.host, port=args.port)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
