"""最小 Web 界面：一个静态页面 + 四个 JSON 接口。没有认证，默认只绑定 127.0.0.1。"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from .agent import Agent
from .config import Settings
from .drafts import DraftRejected, DraftStore
from .providers import ProviderError, make_provider

STATIC = Path(__file__).parent / "static"


class AskBody(BaseModel):
    question: str = Field(min_length=1, max_length=500)


def create_app(settings: Settings | None = None, model: str = "fake") -> FastAPI:
    settings = settings or Settings.from_env()
    drafts = DraftStore(settings.drafts_db)
    app = FastAPI(title="订单运营助手", docs_url=None, redoc_url=None)
    state: dict = {}

    def agent() -> Agent:
        if "agent" not in state:
            try:
                state["agent"] = Agent(make_provider(model), settings, drafts)
            except ProviderError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from None
        return state["agent"]

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.post("/api/ask")
    def ask(body: AskBody):
        res = agent().run(body.question)
        return res.to_dict()

    @app.get("/api/drafts")
    def list_drafts(status: str | None = None):
        return drafts.list(status)

    @app.post("/api/drafts/{draft_id}/{decision}")
    def decide(draft_id: int, decision: str):
        if decision not in ("approve", "reject"):
            raise HTTPException(status_code=404)
        try:
            return drafts.decide(draft_id, approve=decision == "approve")
        except DraftRejected as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.get("/api/info")
    def info():
        return {"provider": model, "note": "审批只修改草稿状态，不会写业务库"}

    return app
