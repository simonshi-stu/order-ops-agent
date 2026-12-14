"""Agent 循环：模型 ⇄ 工具，直到模型给出最终回答或达到最大步数。

每次运行记录完整 trace（工具名、参数、结果摘要、耗时）以及 token / 费用 / 延迟。
最终回答后面由代码追加“口径”和“依据”，依据来自真实的工具调用记录，而不是模型自述。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field

from .config import Settings
from .drafts import DraftStore
from .metrics import CONVENTION
from .prompts import build_system_prompt
from .providers import ChatProvider, ProviderError
from .tools import Toolbox, summarize_result, tool_specs

MAX_TOOL_RESULT_CHARS = 12000
DATA_TOOLS = {"run_readonly_sql", "sales_summary", "refund_summary", "low_stock_forecast", "order_status"}


@dataclass
class TraceStep:
    step: int
    tool: str
    arguments: dict | str
    ok: bool
    summary: str
    elapsed_ms: int
    result: dict


@dataclass
class RunResult:
    run_id: str
    question: str
    answer: str
    model_answer: str
    provider: str
    model: str
    trace: list[TraceStep] = field(default_factory=list)
    steps: int = 0
    stop_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_estimated: bool = False
    cost: float | None = None
    cost_currency: str = "CNY"
    latency_ms: int = 0

    @property
    def tools_used(self) -> list[str]:
        return [t.tool for t in self.trace]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["tools_used"] = self.tools_used
        return d


def _fmt_args(args) -> str:
    if isinstance(args, dict):
        if set(args) == {"sql"}:
            return " ".join(str(args["sql"]).split())
        return ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
    return str(args)


def build_footer(trace: list[TraceStep], answer: str) -> str:
    lines = []
    if any(t.tool in DATA_TOOLS for t in trace) and "Asia/Shanghai" not in answer:
        lines.append(f"口径：{CONVENTION}。")
    lines.append("依据：")
    if not trace:
        lines.append("- 未调用数据工具")
    for t in trace:
        lines.append(f"- {t.tool}({_fmt_args(t.arguments)}) → {t.summary}")
    return "\n".join(lines)


class Agent:
    def __init__(self, provider: ChatProvider, settings: Settings, drafts: DraftStore | None = None):
        self.provider = provider
        self.settings = settings
        self.drafts = drafts or DraftStore(settings.drafts_db)

    def run(self, question: str) -> RunResult:
        run_id = uuid.uuid4().hex[:12]
        tools = Toolbox(
            self.settings.shop_db,
            self.drafts,
            row_cap=self.settings.sql_row_cap,
            time_cap_s=self.settings.sql_time_cap_s,
            run_id=run_id,
        )
        specs = tool_specs()
        messages: list[dict] = [
            {"role": "system", "content": build_system_prompt(tools.today)},
            {"role": "user", "content": question},
        ]
        res = RunResult(
            run_id=run_id,
            question=question,
            answer="",
            model_answer="",
            provider=self.provider.name,
            model=self.provider.model,
            cost_currency=self.settings.price_currency,
        )
        started = time.monotonic()
        final: str | None = None
        for step in range(1, self.settings.max_steps + 1):
            res.steps = step
            try:
                reply = self.provider.complete(messages, specs)
            except ProviderError as exc:
                res.stop_reason = "provider_error"
                final = f"模型调用失败：{exc}"
                break
            res.prompt_tokens += reply.prompt_tokens
            res.completion_tokens += reply.completion_tokens
            res.tokens_estimated = res.tokens_estimated or reply.tokens_estimated
            if not reply.tool_calls:
                final = reply.content or ""
                res.stop_reason = "answer"
                break
            messages.append(
                {
                    "role": "assistant",
                    "content": reply.content,
                    "tool_calls": [
                        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": c.arguments}}
                        for c in reply.tool_calls
                    ],
                }
            )
            for call in reply.tool_calls:
                t0 = time.monotonic()
                result = tools.call(call.name, call.arguments)
                try:
                    shown_args = json.loads(call.arguments)
                except (json.JSONDecodeError, TypeError):
                    shown_args = call.arguments
                res.trace.append(
                    TraceStep(
                        step=step,
                        tool=call.name,
                        arguments=shown_args,
                        ok=bool(result.get("ok")),
                        summary=summarize_result(result),
                        elapsed_ms=int((time.monotonic() - t0) * 1000),
                        result=result,
                    )
                )
                content = json.dumps(result, ensure_ascii=False, default=str)
                if len(content) > MAX_TOOL_RESULT_CHARS:
                    content = content[:MAX_TOOL_RESULT_CHARS] + "…（结果过长已截断）"
                messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
        if final is None:
            res.stop_reason = "max_steps"
            final = f"达到最大步数（{self.settings.max_steps}）仍未得到结论，已停止。请把问题拆小一些再问。"
        res.latency_ms = int((time.monotonic() - started) * 1000)
        res.cost = self.settings.cost(res.prompt_tokens, res.completion_tokens)
        res.model_answer = final
        res.answer = f"{final.rstrip()}\n\n{build_footer(res.trace, final)}"
        return res
