"""SQLite 事件存储（append-only 日志）。

单文件 SQLite，WAL 模式；进程内写锁 + ``BEGIN IMMEDIATE`` 双保险。
``version`` 取事件最大 id，供撤球做乐观并发控制。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    game_second INTEGER NOT NULL,
    team        TEXT,
    other_team  TEXT,
    player      TEXT,
    payload     TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_order ON events (game_second, id);
"""


class EventStore:
    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = db_path or os.environ.get(
            "PENALTY_DB_PATH", "/data/penalty_box.db")
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._tx_failed = False
        self._commits = 0
        self._rollbacks = 0
        self._conn = sqlite3.connect(
            self.db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)

    @property
    def commit_count(self) -> int:
        """已完成的写事务提交次数（同秒记罚合批只算一次）。"""
        return self._commits

    @property
    def rollback_count(self) -> int:
        """已回滚的写事务次数（写库失败整组回滚时 +1）。"""
        return self._rollbacks

    @contextmanager
    def read_lock(self) -> Iterator[None]:
        """读临界区：与写事务互斥。

        写事务（含同秒记罚的整组合批）全程持有同一把锁，因此查询只能看到
        整组写入之前或提交之后的完整状态，绝不会读到组内半截数据。
        """
        with self._lock:
            yield

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        # RLock + 事务深度计数：外层加锁负责 BEGIN/COMMIT，
        # 同线程内嵌套调用直接复用当前事务。
        with self._lock:
            outer = self._tx_depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
                self._tx_failed = False
            self._tx_depth += 1
            try:
                yield
                if outer and self._tx_failed:
                    self._conn.execute("ROLLBACK")
                    self._rollbacks += 1
                elif outer:
                    self._conn.execute("COMMIT")
                    self._commits += 1
            except Exception:
                if outer:
                    if self._conn.in_transaction:
                        self._conn.execute("ROLLBACK")
                        self._rollbacks += 1
                else:
                    # 内层失败：标记事务，外层结束时统一回滚
                    self._tx_failed = True
                raise
            finally:
                self._tx_depth -= 1

    def add_event(
        self,
        kind: str,
        game_second: int,
        team: str | None = None,
        other_team: str | None = None,
        player: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.write_lock():
            created_at = datetime.now(timezone.utc).isoformat()
            cur = self._conn.execute(
                "INSERT INTO events (kind, game_second, team, other_team, "
                "player, payload, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (kind, game_second, team, other_team, player,
                 json.dumps(payload) if payload is not None else None,
                 created_at),
            )
            return self.get_event(cur.lastrowid)

    def get_event(self, event_id: int) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return _row_to_event(row)

    def list_events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM events ORDER BY id ASC").fetchall()
        return [_row_to_event(r) for r in rows]

    def version(self) -> int:
        row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS v FROM events").fetchone()
        return int(row["v"])

    def close(self) -> None:
        self._conn.close()


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "game_second": row["game_second"],
        "team": row["team"],
        "other_team": row["other_team"],
        "player": row["player"],
        "payload": json.loads(row["payload"]) if row["payload"] else None,
        "created_at": row["created_at"],
    }
