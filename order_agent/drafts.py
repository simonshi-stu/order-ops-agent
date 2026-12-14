"""待审批动作草稿。独立的可写 SQLite 文件，与业务库物理隔离。

审批（approve/reject）只修改草稿状态，不会对业务表做任何写入——真正执行由人在后台完成。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ALLOWED_KINDS = {
    "restock_suggestion": "补货建议",
    "refund_request": "退款申请",
    "order_followup": "订单跟进提醒",
}
MAX_PAYLOAD_BYTES = 2000

DRAFTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS action_drafts (
 id INTEGER PRIMARY KEY,
 kind TEXT NOT NULL,
 payload_json TEXT NOT NULL,
 reason TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','APPROVED','REJECTED')),
 run_id TEXT,
 created_at TEXT NOT NULL,
 decided_at TEXT
);
"""


class DraftRejected(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DraftStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(DRAFTS_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def create(self, kind: str, payload: dict, reason: str, run_id: str | None = None) -> dict:
        if kind not in ALLOWED_KINDS:
            raise DraftRejected(
                f"不支持的草稿类型 {kind!r}；只允许：{', '.join(ALLOWED_KINDS)}。删除或修改数据的请求不能起草。"
            )
        if not isinstance(payload, dict):
            raise DraftRejected("payload 必须是 JSON 对象")
        if not isinstance(reason, str) or not reason.strip():
            raise DraftRejected("必须填写 reason")
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if len(body.encode()) > MAX_PAYLOAD_BYTES:
            raise DraftRejected("payload 过大")
        conn = self._conn()
        try:
            cur = conn.execute(
                "INSERT INTO action_drafts(kind,payload_json,reason,status,run_id,created_at) "
                "VALUES (?,?,?,'PENDING',?,?)",
                (kind, body, reason.strip()[:500], run_id, _now()),
            )
            conn.commit()
            return self.get(cur.lastrowid)
        finally:
            conn.close()

    def get(self, draft_id: int) -> dict | None:
        conn = self._conn()
        try:
            row = conn.execute("SELECT * FROM action_drafts WHERE id=?", (draft_id,)).fetchone()
            return _row(row) if row else None
        finally:
            conn.close()

    def list(self, status: str | None = None) -> list[dict]:
        conn = self._conn()
        try:
            if status:
                rows = conn.execute("SELECT * FROM action_drafts WHERE status=? ORDER BY id DESC", (status,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM action_drafts ORDER BY id DESC").fetchall()
            return [_row(r) for r in rows]
        finally:
            conn.close()

    def count(self) -> int:
        conn = self._conn()
        try:
            return conn.execute("SELECT COUNT(*) FROM action_drafts").fetchone()[0]
        finally:
            conn.close()

    def decide(self, draft_id: int, approve: bool) -> dict:
        """只改草稿状态。已经处理过的草稿不能再改。"""
        conn = self._conn()
        try:
            cur = conn.execute(
                "UPDATE action_drafts SET status=?, decided_at=? WHERE id=? AND status='PENDING'",
                ("APPROVED" if approve else "REJECTED", _now(), draft_id),
            )
            conn.commit()
            if cur.rowcount != 1:
                raise DraftRejected("草稿不存在或已处理")
        finally:
            conn.close()
        return self.get(draft_id)


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["payload"] = json.loads(d.pop("payload_json"))
    d["kind_label"] = ALLOWED_KINDS.get(d["kind"], d["kind"])
    return d
