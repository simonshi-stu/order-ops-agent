"""配置：路径、模型、单价。只从环境变量（或被 .gitignore 忽略的 .env）读取。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def load_dotenv(path: Path | None = None) -> None:
    """极简 .env 读取：KEY=VALUE，# 开头为注释；不覆盖已存在的环境变量。"""
    path = path or PROJECT_ROOT / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _float_env(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


@dataclass
class Settings:
    shop_db: Path
    drafts_db: Path
    max_steps: int = 8
    sql_row_cap: int = 200
    sql_time_cap_s: float = 2.0
    price_input_per_m: float | None = None
    price_output_per_m: float | None = None
    price_currency: str = "CNY"

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        data_dir = Path(os.environ.get("ORDER_AGENT_DATA_DIR", PROJECT_ROOT / "data"))
        return cls(
            shop_db=Path(os.environ.get("ORDER_AGENT_SHOP_DB", data_dir / "shop.db")),
            drafts_db=Path(os.environ.get("ORDER_AGENT_DRAFTS_DB", data_dir / "drafts.db")),
            max_steps=int(os.environ.get("ORDER_AGENT_MAX_STEPS", "8")),
            price_input_per_m=_float_env("ORDER_AGENT_PRICE_INPUT_PER_M"),
            price_output_per_m=_float_env("ORDER_AGENT_PRICE_OUTPUT_PER_M"),
            price_currency=os.environ.get("ORDER_AGENT_PRICE_CURRENCY", "CNY"),
        )

    def cost(self, prompt_tokens: int, completion_tokens: int) -> float | None:
        """按每百万 token 单价估算费用；没配置单价时返回 None，而不是猜一个数。"""
        if self.price_input_per_m is None or self.price_output_per_m is None:
            return None
        return round(
            prompt_tokens / 1e6 * self.price_input_per_m + completion_tokens / 1e6 * self.price_output_per_m,
            6,
        )
