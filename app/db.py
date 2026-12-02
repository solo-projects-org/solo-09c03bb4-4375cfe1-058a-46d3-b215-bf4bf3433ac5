"""SQLite 连接、表结构与事务。

写操作在单连接 + 显式 BEGIN IMMEDIATE 事务中完成：
考生记录与受影响的汇总在同一事务内提交，要么一起生效，要么整体回滚，
失败时保留原数据。WAL 模式保证更正期间读请求照常按已提交数据换算。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from collections.abc import Iterator

from .cache import group_cache
from .config import database_url

_write_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(
        database_url(),
        timeout=30.0,
        isolation_level=None,  # 事务由代码显式控制
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db() -> None:
    """幂等建表：CREATE TABLE IF NOT EXISTS，可在新库上重复调用。"""
    conn = _connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS examinees (
                exam_id       TEXT PRIMARY KEY,
                paper         TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                total_score   INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 150),
                common_json   TEXT NOT NULL,
                group_key     TEXT NOT NULL,
                updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
            )
            """
        )
        # 汇总：卷型 × 公共题组 × 总分 -> 人数
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS score_summary (
                paper        TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                group_key    TEXT NOT NULL,
                total_score  INTEGER NOT NULL CHECK (total_score BETWEEN 0 AND 150),
                headcount    INTEGER NOT NULL CHECK (headcount >= 0),
                PRIMARY KEY (paper, group_key, total_score)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_summary_paper_group "
            "ON score_summary(paper, group_key)"
        )
        # 组分布版本：每个 (卷型, 公共题组) 一行，写事务内随汇总变动一并 +1。
        # 试算在同一只读快照内核对 rev，决定缓存累计人数能否复用。
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS group_versions (
                paper     TEXT NOT NULL CHECK (paper IN ('A', 'B')),
                group_key TEXT NOT NULL,
                rev       INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (paper, group_key)
            )
            """
        )
    finally:
        conn.close()
    # 新库（或测试重建库）后进程内缓存不得携带旧库的版本标记。
    group_cache.clear()


def bump_group_versions(
    conn: sqlite3.Connection, keys: list[tuple[str, str]]
) -> None:
    """在当前写事务内为受影响的 (paper, group_key) 各递增一次 rev。

    同一事务内调用：若后续步骤失败，事务整体回滚，版本号也回到原状。
    """
    seen: set[tuple[str, str]] = set()
    for key in keys:
        if key in seen:
            continue
        seen.add(key)
        conn.execute(
            """
            INSERT INTO group_versions (paper, group_key, rev)
            VALUES (?, ?, 1)
            ON CONFLICT(paper, group_key)
            DO UPDATE SET rev = group_versions.rev + 1
            """,
            key,
        )


def get_read_conn() -> sqlite3.Connection:
    """只读连接：每次请求独立连接，只看到已提交的数据。"""
    return _connect()


@contextmanager
def read_snapshot() -> Iterator[sqlite3.Connection]:
    """开启一个只读快照事务。

    WAL 下事务内的所有 SELECT 共享同一已提交快照：一次试算的缺样检查、
    版本核对与两卷曲线读取不会被试算期间提交的录分/更正拆散。
    """
    conn = _connect()
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


@contextmanager
def write_tx() -> Iterator[sqlite3.Connection]:
    """串行化的写事务，BEGIN IMMEDIATE 立即拿写锁。"""
    with _write_lock:
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
