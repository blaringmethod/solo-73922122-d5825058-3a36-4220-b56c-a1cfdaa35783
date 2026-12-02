"""SQLite 持久化层。

表：
- coupons  同批试片（每张登记两头刀数、设定总量、实测总去料闭区间）
- orders   核算单（保存核算时入账读数快照，同单结果共用同一份校准结果）
- order_pieces  单内各片的输入与结果

并发约定
--------
- 同一进程内的线程锁在多服务进程之间没有意义，因此这里不依赖进程内锁；
  试片的“读取全部现行试片 → 校验可行性 → 写入”必须是一个原子事务，
  统一使用 ``BEGIN IMMEDIATE`` 在事务开始时即取得 SQLite 写锁，使多个
  服务进程共享同一个 ``reground.db`` 时也按同一种顺序串行执行。
- 校验不通过时不执行任何写语句，事务回滚，原记录保持不变。
- 写事务等待锁的时长为 30 秒（``busy_timeout``）。核算单的读取快照与
  计算不在写事务内，因此校验试片期间仍可核算并发；只有最后落库会短暂
  排队，且落库内容仍是它读到的那一份已入账读数。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from pathlib import Path

from .domain import feasible_biases

DB_PATH = Path(
    os.environ.get(
        "REGROUND_DB_PATH",
        Path(__file__).resolve().parent.parent / "data" / "reground.db",
    )
)
BUSY_TIMEOUT_MS = 30_000


class Infeasible(Exception):
    """写入后不存在任何共同成立的偏差对，调用方应返回 409。"""


class NotFound(Exception):
    """目标试片不存在（可能已被另一请求删除），调用方应返回 404。"""


def get_conn() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        DB_PATH,
        timeout=BUSY_TIMEOUT_MS / 1000,
        check_same_thread=False,
        isolation_level=None,  # 事务边界由下面的显式 BEGIN/COMMIT 控制
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    return conn


@contextlib.contextmanager
def write_txn():
    """显式写事务：BEGIN IMMEDIATE 先拿写锁，跨进程串行化校验与写入。"""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
    finally:
        conn.close()


def init_db() -> None:
    conn = get_conn()
    try:
        # WAL：写事务进行中读请求仍能看到最近一次已提交的完整快照。
        # 多个进程同时首次启动时 PRAGMA 可能短暂拿不到排他锁：已有库文件
        # 已是 WAL 模式时会直接返回 "wal"，失败也不影响正确性，忽略即可。
        try:
            conn.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError:
            pass
        _create_tables(conn)
    finally:
        conn.close()


def _create_tables(conn: sqlite3.Connection) -> None:
    # 首个进程建表后第二个进程再执行是幂等的；极短竞争时重试一次。
    for attempt in range(2):
        try:
            conn.executescript(_SCHEMA)
            return
        except sqlite3.OperationalError as exc:
            if attempt == 1 or "locked" not in str(exc):
                raise


_SCHEMA = """
            CREATE TABLE IF NOT EXISTS coupons (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id      TEXT NOT NULL DEFAULT 'default',
                cuts_a        INTEGER NOT NULL,
                cuts_b        INTEGER NOT NULL,
                setting_total INTEGER NOT NULL,
                measured_lo   INTEGER NOT NULL,
                measured_hi   INTEGER NOT NULL,
                created_at    TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS orders (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                status          TEXT NOT NULL,
                created_at      TEXT NOT NULL DEFAULT (datetime('now')),
                coupon_snapshot TEXT NOT NULL,
                feasible_count  INTEGER NOT NULL,
                feasible_pairs  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS order_pieces (
                id                    INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id              INTEGER NOT NULL REFERENCES orders(id),
                piece_no              INTEGER NOT NULL,
                initial_thickness     INTEGER NOT NULL,
                scratch_depth         INTEGER NOT NULL,
                min_final_thickness   INTEGER NOT NULL,
                cuts_a_done           INTEGER NOT NULL,
                cuts_b_done           INTEGER NOT NULL,
                setting_total_used    INTEGER NOT NULL,
                next_head             TEXT NOT NULL,
                result                TEXT NOT NULL,
                UNIQUE(order_id, piece_no)
            );
"""


def coupon_fields(row: dict) -> dict:
    """取出参与校准的字段（去掉 id / 时间戳等存储细节）。"""
    return {
        "cuts_a": row["cuts_a"],
        "cuts_b": row["cuts_b"],
        "setting_total": row["setting_total"],
        "measured_lo": row["measured_lo"],
        "measured_hi": row["measured_hi"],
    }


def _select_coupons(conn: sqlite3.Connection, batch_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM coupons WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()
    return [dict(r) for r in rows]


def list_coupons(batch_id: str = "default") -> list[dict]:
    """读取现行试片。单条 SELECT 只看到某个已提交的一致状态。"""
    conn = get_conn()
    try:
        return _select_coupons(conn, batch_id)
    finally:
        conn.close()


def insert_coupon_checked(data: dict, batch_id: str = "default") -> dict:
    """在校验通过的同一事务内新增试片。

    若“现行试片 + 新试片”不存在共同偏差对，抛 Infeasible，且不写入任何行。
    """
    with write_txn() as conn:
        existing = _select_coupons(conn, batch_id)
        if not feasible_biases([coupon_fields(c) for c in existing] + [data]):
            raise Infeasible
        cur = conn.execute(
            """INSERT INTO coupons
               (batch_id, cuts_a, cuts_b, setting_total, measured_lo, measured_hi)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                batch_id,
                data["cuts_a"],
                data["cuts_b"],
                data["setting_total"],
                data["measured_lo"],
                data["measured_hi"],
            ),
        )
        row = conn.execute("SELECT * FROM coupons WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_coupon_checked(coupon_id: int, data: dict, batch_id: str = "default") -> dict:
    """在校验通过的同一事务内更正试片。

    目标试片不存在（包括已被另一个请求先行删除）抛 NotFound；
    更正后无共同偏差对抛 Infeasible，且原记录保持不变。
    """
    with write_txn() as conn:
        existing = _select_coupons(conn, batch_id)
        if not any(c["id"] == coupon_id for c in existing):
            raise NotFound
        proposed = [
            data if c["id"] == coupon_id else coupon_fields(c) for c in existing
        ]
        if not feasible_biases(proposed):
            raise Infeasible
        conn.execute(
            """UPDATE coupons SET cuts_a=?, cuts_b=?, setting_total=?,
                  measured_lo=?, measured_hi=?, updated_at=datetime('now')
               WHERE id=?""",
            (
                data["cuts_a"],
                data["cuts_b"],
                data["setting_total"],
                data["measured_lo"],
                data["measured_hi"],
                coupon_id,
            ),
        )
        row = conn.execute("SELECT * FROM coupons WHERE id = ?", (coupon_id,)).fetchone()
        return dict(row)


def insert_coupon(data: dict, batch_id: str = "default") -> dict:
    """不做可行性校验的原始写入（仅供测试/运维构造数据）。"""
    with write_txn() as conn:
        cur = conn.execute(
            """INSERT INTO coupons
               (batch_id, cuts_a, cuts_b, setting_total, measured_lo, measured_hi)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                batch_id,
                data["cuts_a"],
                data["cuts_b"],
                data["setting_total"],
                data["measured_lo"],
                data["measured_hi"],
            ),
        )
        row = conn.execute("SELECT * FROM coupons WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_coupon(coupon_id: int, data: dict) -> dict | None:
    """不做可行性校验的原始更正（仅供测试/运维构造数据）。"""
    with write_txn() as conn:
        exists = conn.execute("SELECT id FROM coupons WHERE id = ?", (coupon_id,)).fetchone()
        if exists is None:
            return None
        conn.execute(
            """UPDATE coupons SET cuts_a=?, cuts_b=?, setting_total=?,
                  measured_lo=?, measured_hi=?, updated_at=datetime('now')
               WHERE id=?""",
            (
                data["cuts_a"],
                data["cuts_b"],
                data["setting_total"],
                data["measured_lo"],
                data["measured_hi"],
                coupon_id,
            ),
        )
        row = conn.execute("SELECT * FROM coupons WHERE id = ?", (coupon_id,)).fetchone()
        return dict(row)


def delete_coupon(coupon_id: int) -> bool:
    with write_txn() as conn:
        cur = conn.execute("DELETE FROM coupons WHERE id = ?", (coupon_id,))
        return cur.rowcount > 0


def save_order(
    coupon_snapshot: list[dict],
    feasible_pairs: list[tuple[int, int]],
    pieces: list[dict],
    status: str,
) -> int:
    with write_txn() as conn:
        cur = conn.execute(
            """INSERT INTO orders (status, coupon_snapshot, feasible_count, feasible_pairs)
               VALUES (?, ?, ?, ?)""",
            (
                status,
                json.dumps(coupon_snapshot, ensure_ascii=False),
                len(feasible_pairs),
                json.dumps(feasible_pairs),
            ),
        )
        order_id = cur.lastrowid
        for p in pieces:
            conn.execute(
                """INSERT INTO order_pieces
                   (order_id, piece_no, initial_thickness, scratch_depth,
                    min_final_thickness, cuts_a_done, cuts_b_done,
                    setting_total_used, next_head, result)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    order_id,
                    p["piece_no"],
                    p["initial_thickness"],
                    p["scratch_depth"],
                    p["min_final_thickness"],
                    p["cuts_a_done"],
                    p["cuts_b_done"],
                    p["setting_total_used"],
                    p["next_head"],
                    json.dumps(p["result"], ensure_ascii=False),
                ),
            )
        return order_id


def get_order(order_id: int) -> dict | None:
    conn = get_conn()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            return None
        out = dict(order)
        rows = conn.execute(
            "SELECT * FROM order_pieces WHERE order_id = ? ORDER BY piece_no", (order_id,)
        ).fetchall()
        out["pieces"] = []
        for r in rows:
            item = dict(r)
            item["result"] = json.loads(item["result"])
            out["pieces"].append(item)
        out["coupon_snapshot"] = json.loads(out["coupon_snapshot"])
        out["feasible_pairs"] = json.loads(out["feasible_pairs"])
        return out
    finally:
        conn.close()
