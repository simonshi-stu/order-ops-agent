"""数据库连接。业务库只以只读方式打开；草稿库是另一个独立文件。"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from .seed import seed_database


def connect_readonly(path: str | Path) -> sqlite3.Connection:
    """用 URI mode=ro 打开，再叠加 PRAGMA query_only，两层都拦写入。"""
    path = Path(path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"数据库不存在：{path.name}，请先运行 python -m order_agent seed")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def ensure_shop_db(path: str | Path) -> Path:
    path = Path(path)
    if not path.is_file():
        seed_database(path)
    return path


def file_sha256(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def business_tables_fingerprint(path: str | Path) -> str:
    """文件哈希之外的第二道检查：每张表的行数 + 内容哈希。"""
    conn = connect_readonly(path)
    try:
        h = hashlib.sha256()
        names = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for name in names:
            h.update(name.encode())
            for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY 1'):
                h.update(repr(tuple(row)).encode())
        return h.hexdigest()
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None
